"""Generate the CNaaS-NMS settings repository from NetBox.

NetBox is the single source of truth. CNaaS reads its settings from a git repository, so this module
renders that repository from NetBox and commits it to a bare repo (served to CNaaS by the ``cnaas-git``
container), then asks CNaaS to refresh.

Mapping NetBox -> CNaaS settings:

=================================================  ============================================
NetBox                                             CNaaS settings file
=================================================  ============================================
config context ``cnaas_base_system`` (site)       global/base_system.yml (ntp, dns, syslog, users...)
VLANs in VLAN group ``campus``                     global/vxlans.yml (vlan_id/vlan_name, vni=10000+vid),
                                                   without the management VLAN
devices with role core|distribution|access,        global/groups.yml (CORE / DIST / ACCESS groups)
not decommissioning
core switch LAG + member interfaces                devices/<core>/interfaces.yml (downlink + aggregate_id)
=================================================  ============================================
"""

import re
import tempfile
from pathlib import Path

import structlog
import yaml
from dulwich import porcelain
from dulwich.repo import Repo

from services import cnaas_client, netbox
from settings import settings

logger = structlog.get_logger(__name__)


def _dump(data: dict) -> str:
    return "---\n" + yaml.safe_dump(data, sort_keys=False, default_flow_style=False)


def _site():
    return netbox.get_site(slug=settings.CAMPUS_SITE_SLUG)


def base_system() -> dict:
    """Merge config contexts named/keyed ``cnaas_base_system`` that apply to the campus site."""
    site = _site()
    data: dict = {}
    if site is None:
        return data
    for ctx in netbox.api.extras.config_contexts.filter(site_id=site.id):
        data.update(ctx.data.get("cnaas_base_system", {}))
    return data


def vxlans() -> dict:
    """Campus VLANs without the management VLAN.

    CNaaS-NMS takes the management VLAN from the mgmtdomain and rejects the settings if it is listed here
    too. ``vlans.j2`` adds it to every switch as ``mgmt``.
    """
    result: dict = {}
    used_names = {"mgmt": settings.CAMPUS_MGMT_VLAN}
    used_vids: set[int] = set()
    for vlan in netbox.get_vlans(group=settings.CAMPUS_SITE_SLUG):
        if vlan.vid == settings.CAMPUS_MGMT_VLAN:
            continue
        if vlan.vid in used_vids:
            raise ValueError(f"VLAN id {vlan.vid} is used more than once in VLAN group {settings.CAMPUS_SITE_SLUG}")
        name = re.sub(r"[^A-Za-z0-9_]", "_", vlan.name)[:32]
        if name in used_names:
            raise ValueError(f"VLANs {used_names[name]} and {vlan.vid} both get the name {name} in CNaaS, rename one")
        used_vids.add(vlan.vid)
        used_names[name] = vlan.vid
        result[name] = {
            "vni": 10000 + vlan.vid,
            "vlan_id": vlan.vid,
            "vlan_name": name,
            "groups": ["ALL"],
        }
    return {"vxlans": result}


def campus_devices() -> list:
    devices = netbox.get_devices(role=list(netbox.ROLE_SLUGS.values()), site=settings.CAMPUS_SITE_SLUG)
    return [d for d in devices if d.status.value != "decommissioning"]


def groups(devices: list) -> dict:
    by_role = {role: [d.name for d in devices if d.role.slug == slug] for role, slug in netbox.ROLE_SLUGS.items()}
    return {
        "groups": [
            {"name": "ALL", "device_filter": {"hostname": ".*"}},
            *({"name": role.upper(), "devices": sorted(names)} for role, names in by_role.items() if names),
        ]
    }


def core_interfaces(device) -> dict:
    """Interfaces.yml for a core switch (CNaaS DIST): every LAG member is a downlink with its aggregate id."""
    interfaces = []
    lags = {i.id: i for i in netbox.get_interfaces(device_id=device.id, type="lag")}
    for iface in netbox.get_interfaces(device_id=device.id):
        if iface.lag and iface.lag.id in lags:
            ae = lags[iface.lag.id].name  # ae<N>
            interfaces.append(
                {
                    "name": iface.name,
                    "ifclass": "downlink",
                    "aggregate_id": int(ae.removeprefix("ae")),
                }
            )
    return {"interfaces": sorted(interfaces, key=lambda i: i["name"])}


def render() -> dict[str, str]:
    """Render the full settings repository as {relative path: file content}.

    CNaaS-NMS rejects the repository if one of these files is missing, so the ones we do not use are empty.
    """
    devices = campus_devices()
    files = {
        "global/base_system.yml": _dump(base_system()),
        "global/vxlans.yml": _dump(vxlans()),
        "global/groups.yml": _dump(groups(devices)),
        "global/routing.yml": _dump({}),
        "fabric/base_system.yml": _dump({}),
        "core/base_system.yml": _dump({}),
        "dist/base_system.yml": _dump({}),
        "access/base_system.yml": _dump({}),
        "firewall/base_system.yml": _dump({}),
        # CNaaS wants these directories, also when they are empty
        "devices/.gitkeep": "",
        "groups/.gitkeep": "",
    }
    for device in devices:
        if device.role.slug == "core":
            files[f"devices/{device.name}/base_system.yml"] = _dump({})
            files[f"devices/{device.name}/interfaces.yml"] = _dump(core_interfaces(device))
            files[f"devices/{device.name}/routing.yml"] = _dump({})
    return files


def commit(files: dict[str, str], message: str) -> str | None:
    """Replace the content of the bare settings repo with ``files``. Returns the new commit id or None."""
    bare = Path(settings.CNAAS_SETTINGS_REPO)
    if not bare.exists():
        logger.warning("Settings repo missing, skipping commit", path=str(bare))
        return None
    with tempfile.TemporaryDirectory() as tmp:
        porcelain.clone(str(bare), tmp, checkout=True)
        work = Path(tmp)
        for old in [p for p in work.rglob("*") if p.is_file() and ".git" not in p.parts]:
            old.unlink()
        for rel, content in files.items():
            target = work / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content)
        porcelain.add(tmp, paths=[str(work / rel) for rel in files])
        repo = Repo(tmp)
        tracked = {p.decode() for p in repo.open_index()}
        removed = [p for p in tracked if p not in files]
        if removed:
            porcelain.remove(tmp, paths=[str(work / p) for p in removed], cached=True)
        status = porcelain.status(tmp)
        if not any(status.staged.values()):
            return None
        sha = porcelain.commit(
            tmp,
            message=message.encode(),
            author=b"Wired Orchestrator <wfo@campus.local>",
            committer=b"Wired Orchestrator <wfo@campus.local>",
        )
        porcelain.push(tmp, str(bare), b"refs/heads/master")
        return sha.decode()


def regenerate(reason: str) -> dict:
    """Render from NetBox, commit and refresh CNaaS. Call it with ``lock_campus``: two at once overwrite each other.

    CNaaS is refreshed also without a new commit, because an earlier attempt may have failed after its commit.
    """
    files = render()
    sha = commit(files, f"wfo: {reason}")
    refresh = cnaas_client.refresh_repository("settings")
    return {"settings_commit": sha, "settings_files": sorted(files), "settings_refresh": refresh}
