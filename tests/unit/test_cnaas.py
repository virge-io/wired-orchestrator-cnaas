"""Unit tests for the CNaaS integration that run without NetBox/CNaaS (mock mode + fakes)."""

import subprocess
from pathlib import Path
from types import SimpleNamespace as NS

import httpx
import pytest
import yaml
from jinja2 import Environment, FileSystemLoader, StrictUndefined

from services import cnaas_client, cnaas_settings
from settings import settings

TEMPLATES = Path(__file__).parents[2] / "cnaas" / "templates" / "junos"


def test_mock_mode_returns_canned_data(monkeypatch):
    monkeypatch.setattr(settings, "CNAAS_ENABLED", False)
    assert cnaas_client.discovered_devices()[0]["state"] == "DISCOVERED"
    assert cnaas_client.wait_for_job(None)["status"] == "FINISHED"
    assert cnaas_client.init_check(1, "sw1", "ACCESS")["compatible"] is True
    assert cnaas_client.syncto("sw1") is None


def test_job_diff_extracts_device_diffs():
    job = {"result": {"devices": {"core1": {"job_tasks": [{"diff": "+ set foo"}, {"diff": ""}]}}}}
    assert cnaas_client.job_diff(job) == "# core1\n+ set foo"


def test_wait_for_job_raises_on_exception(monkeypatch):
    monkeypatch.setattr(settings, "CNAAS_ENABLED", True)
    monkeypatch.setattr(cnaas_client, "get_job", lambda job_id: {"status": "EXCEPTION", "exception": "boom"})
    with pytest.raises(cnaas_client.CnaasError, match="boom"):
        cnaas_client.wait_for_job(7)


def test_only_a_404_means_that_cnaas_has_no_such_device(monkeypatch):
    answers = iter([404, 502, 401])
    transport = httpx.MockTransport(lambda _: httpx.Response(next(answers), json={"status": "error", "data": "x"}))
    monkeypatch.setattr(settings, "CNAAS_ENABLED", True)
    monkeypatch.setattr(cnaas_client, "_client", lambda: httpx.Client(base_url="https://cnaas", transport=transport))
    assert cnaas_client.get_device("sw1") is None
    for _ in range(2):
        with pytest.raises(cnaas_client.CnaasError):
            cnaas_client.get_device("sw1")


def test_wait_for_state_survives_a_short_outage(monkeypatch):
    answers = iter([httpx.Response(502), httpx.Response(200, json={"data": {"devices": [{"state": "MANAGED"}]}})])
    transport = httpx.MockTransport(lambda _: next(answers))
    monkeypatch.setattr(settings, "CNAAS_ENABLED", True)
    monkeypatch.setattr(cnaas_client, "_client", lambda: httpx.Client(base_url="https://cnaas", transport=transport))
    assert cnaas_client.wait_for_state("sw1", "MANAGED", interval=0)["state"] == "MANAGED"


@pytest.mark.parametrize(
    "vlans, message",
    [
        ([(200, "staff"), (200, "guest")], "VLAN id 200 is used more than once"),
        ([(200, "Staff WiFi"), (201, "Staff-WiFi")], "VLANs 200 and 201 both get the name Staff_WiFi"),
        ([(200, "a" * 32 + "1"), (201, "a" * 32 + "2")], "VLANs 200 and 201 both get the name"),
        ([(200, "mgmt")], "VLANs 100 and 200 both get the name mgmt"),
    ],
)
def test_conflicting_vlans_are_reported(monkeypatch, vlans, message):
    monkeypatch.setattr(cnaas_settings.netbox, "get_vlans", lambda **kw: [NS(vid=v, name=n) for v, n in vlans])
    with pytest.raises(ValueError, match=message):
        cnaas_settings.vxlans()


def _fake_netbox(monkeypatch):
    core = NS(id=1, name="core1", role=NS(slug="core"))
    dist = NS(id=2, name="dist1", role=NS(slug="distribution"))
    lag = NS(id=10, name="ae3", description="corelink to dist1:ae0", lag=None)
    members = [NS(id=11 + i, name=f"xe-0/0/{i}", lag=NS(id=10)) for i in range(2)]
    other = NS(id=20, name="xe-0/0/9", lag=None)

    def get_interfaces(device_id, type=None):
        if device_id != 1:
            return []
        return [lag] if type == "lag" else [lag, *members, other]

    nb = cnaas_settings.netbox
    monkeypatch.setattr(nb, "get_interfaces", get_interfaces)
    monkeypatch.setattr(nb, "get_vlans", lambda **kw: [NS(vid=100, name="mgmt"), NS(vid=200, name="Staff WiFi")])
    monkeypatch.setattr(cnaas_settings, "campus_devices", lambda: [core, dist])
    monkeypatch.setattr(cnaas_settings, "base_system", lambda: {"ntp_servers": [{"host": "10.0.0.1"}]})


def test_render_maps_netbox_to_cnaas_settings(monkeypatch):
    _fake_netbox(monkeypatch)
    files = cnaas_settings.render()
    interfaces = yaml.safe_load(files["devices/core1/interfaces.yml"])["interfaces"]
    assert interfaces == [
        {
            "name": "xe-0/0/0",
            "ifclass": "downlink",
            "aggregate_id": 3,
        },
        {
            "name": "xe-0/0/1",
            "ifclass": "downlink",
            "aggregate_id": 3,
        },
    ]
    vx = yaml.safe_load(files["global/vxlans.yml"])["vxlans"]
    # Without the management VLAN: CNaaS-NMS rejects a VLAN that is also in a mgmtdomain
    assert vx == {"Staff_WiFi": {"vni": 10200, "vlan_id": 200, "vlan_name": "Staff_WiFi", "groups": ["ALL"]}}
    groups = {g["name"]: g for g in yaml.safe_load(files["global/groups.yml"])["groups"]}
    assert groups["CORE"]["devices"] == ["core1"] and groups["DIST"]["devices"] == ["dist1"]
    assert "devices/dist1/interfaces.yml" not in files  # access-type devices get uplinks via LLDP


def test_decommissioned_switch_leaves_the_settings(monkeypatch):
    devices = [
        NS(name=n, role=NS(slug="distribution"), status=NS(value=s))
        for n, s in (("a", "active"), ("b", "decommissioning"), ("c", "planned"))
    ]
    monkeypatch.setattr(cnaas_settings.netbox, "get_devices", lambda **kw: devices)
    groups = cnaas_settings.groups(cnaas_settings.campus_devices())["groups"]
    assert groups[1:] == [{"name": "DIST", "devices": ["a", "c"]}]


def test_commit_to_bare_repo_is_idempotent(monkeypatch, tmp_path):
    bare = tmp_path / "settings.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "master", str(bare)], check=True)
    work = tmp_path / "seed"
    subprocess.run(["git", "init", "-q", "-b", "master", str(work)], check=True)
    (work / "README").write_text("seed")
    subprocess.run(["git", "-C", str(work), "add", "."], check=True)
    subprocess.run(
        ["git", "-C", str(work), "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "seed"], check=True
    )
    subprocess.run(["git", "-C", str(work), "push", "-q", str(bare), "master"], check=True)
    monkeypatch.setattr(settings, "CNAAS_SETTINGS_REPO", str(bare))

    files = {"global/base_system.yml": "---\nntp_servers: []\n"}
    assert cnaas_settings.commit(files, "first")
    assert cnaas_settings.commit(files, "again") is None  # nothing changed
    tree = subprocess.run(
        ["git", "-C", str(bare), "ls-tree", "-r", "--name-only", "master"], capture_output=True, text=True, check=True
    ).stdout.split()
    assert tree == ["global/base_system.yml"]  # stale files removed


@pytest.mark.parametrize("entry", ["core.j2", "access.j2"])
def test_junos_templates_render(entry):
    env = Environment(loader=FileSystemLoader(TEMPLATES), undefined=StrictUndefined, extensions=["jinja2.ext.do"])
    ctx = {
        "host": "sw1",
        "mgmt_ip": "10.100.0.10",
        "mgmt_ipif": "10.100.0.10/24",
        "infra_ip": "10.100.255.1",
        "mgmt_gw": "10.100.0.1",
        "domain_name": "campus.local",
        "banner_login": "",
        "TEMPLATE_SECRET_ROOT_HASH": "x",
        "TEMPLATE_SECRET_CNAAS_HASH": "y",
        "users": [],
        "dns_servers": [],
        "syslog_servers": [],
        "ntp_servers": [{"host": "10.0.0.1"}],
        "vxlans": {"staff": {"vlan_id": 200, "vlan_name": "staff"}},
        "mgmtdomains": [{"ipv4_gw": "10.100.0.1/24", "vlan": 100}],
        "interfaces": [
            {
                "name": "xe-0/0/0",
                "ifclass": "downlink",
                "aggregate_id": 3,
                "enabled": True,
                "data": {"description": "dist1"},
            },
            {"name": "xe-0/0/1", "ifclass": "downlink", "aggregate_id": 3, "data": {}},
            {"name": "ge-0/0/0", "ifclass": "ACCESS_UPLINK", "data": {}},
            {"name": "ge-0/0/5", "ifclass": "ACCESS_UNTAGGED", "data": {"untagged_vlan": 200}},
        ],
    }
    if entry == "access.j2":
        ctx["mgmt_vlan_id"] = 100  # CNaaS passes this to ACCESS devices only
    config = env.get_template(entry).render(**ctx)
    assert "host-name sw1;" in config
    assert config.count("{") == config.count("}")
    assert config.count('description "dist1";') == (entry == "core.j2")
    assert ("ae3 {" in config) if entry == "core.j2" else ("802.3ad ae0;" in config)
    rstp = " ".join(
        config.split("rstp {")[1].split("vlans {")[0].split("interfaces {")[0].split("chassis {")[0].split()
    )
    if entry == "core.j2":
        assert rstp.startswith("bridge-priority 28k; interface ae3; }")
    else:
        assert rstp.startswith("interface ae0; interface ge-0/0/5 { edge; } }")


@pytest.mark.parametrize("address, priority", [("10.100.0.2", "4k"), ("10.100.0.3", "8k"), ("10.100.0.5", "16k")])
def test_the_first_core_switch_is_the_spanning_tree_root(address, priority):
    env = Environment(loader=FileSystemLoader(TEMPLATES))
    domain = {"ipv4_gw": "10.100.0.1/24", "vlan": 100}
    config = env.get_template("core.j2").render(host="core", mgmt_ip=address, mgmtdomains=[domain])
    assert f"bridge-priority {priority};" in config
    assert "interface ae" not in config.split("rstp {")[1].split("}")[0]
