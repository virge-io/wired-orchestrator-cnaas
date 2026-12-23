"""In-memory NetBox at the HTTP level: mount it on the pynetbox session and the real client code runs unchanged.

It covers what the campus workflows use and is strict: an unknown endpoint, filter or field fails the test instead of
returning something plausible. Run the same tests against a real NetBox with NETBOX_TEST_URL (see docs/tests/workflows.md)
to check that this fake still behaves like one.
"""

import copy
import json
from collections.abc import Callable
from ipaddress import ip_interface, ip_network
from typing import Any
from urllib.parse import parse_qsl, urlsplit

from requests import PreparedRequest, Response
from requests.adapters import BaseAdapter

# Foreign keys: field -> endpoint it points to
SITE, DEVICE, INTERFACE, IP, VLAN_GROUP = (
    "dcim/sites",
    "dcim/devices",
    "dcim/interfaces",
    "ipam/ip-addresses",
    "ipam/vlan-groups",
)
RELATIONS: dict[str, dict[str, str]] = {
    "dcim/platforms": {"manufacturer": "dcim/manufacturers"},
    "dcim/device-types": {"manufacturer": "dcim/manufacturers"},
    "dcim/interface-templates": {"device_type": "dcim/device-types"},
    "dcim/racks": {"site": SITE},
    DEVICE: {
        "role": "dcim/device-roles",
        "device_type": "dcim/device-types",
        "site": SITE,
        "platform": "dcim/platforms",
        "rack": "dcim/racks",
        "primary_ip4": IP,
    },
    INTERFACE: {"device": DEVICE, "lag": INTERFACE},
    "ipam/vlans": {"group": VLAN_GROUP},
}
DEFAULTS: dict[str, dict[str, Any]] = {
    "extras/tags": {},
    "extras/custom-fields": {},
    "extras/config-contexts": {"sites": [], "data": {}},
    "dcim/manufacturers": {},
    "dcim/platforms": {"manufacturer": None},
    "dcim/device-types": {"u_height": 1.0, "is_full_depth": True},
    "dcim/interface-templates": {},
    "dcim/device-roles": {},
    SITE: {"status": "active"},
    "dcim/racks": {"u_height": 42},
    DEVICE: {
        "status": "active",
        "serial": "",
        "platform": None,
        "rack": None,
        "position": None,
        "face": None,
        "primary_ip4": None,
        "tags": [],
        "custom_fields": {},
    },
    INTERFACE: {
        "enabled": True,
        "mgmt_only": False,
        "description": "",
        "mode": None,
        "speed": None,
        "lag": None,
        "cable": None,
        "tagged_vlans": [],
    },
    "dcim/cables": {"status": "connected", "label": ""},
    "ipam/prefixes": {"status": "active", "description": "", "scope_type": None, "scope_id": None},
    IP: {
        "status": "active",
        "role": None,
        "description": "",
        "dns_name": "",
        "assigned_object_type": None,
        "assigned_object_id": None,
    },
    VLAN_GROUP: {"scope_type": None, "scope_id": None},
    "ipam/vlans": {"status": "active"},
}
REQUIRED: dict[str, tuple[str, ...]] = {
    DEVICE: ("name", "role", "device_type", "site"),
    INTERFACE: ("device", "name", "type"),
    IP: ("address",),
    "ipam/prefixes": ("prefix",),
    "ipam/vlans": ("vid", "name"),
}
UNIQUE: dict[str, tuple[tuple[str, ...], ...]] = {
    DEVICE: (("name", "site"),),
    INTERFACE: (("device", "name"),),
    IP: (("address",),),
    "ipam/prefixes": (("prefix",),),
    "ipam/vlans": (("group", "vid"), ("group", "name")),
}
CHOICES = {
    DEVICE: ("status", "face"),
    INTERFACE: ("type", "mode"),
    SITE: ("status",),
    IP: ("status", "role"),
    "ipam/prefixes": ("status",),
    "ipam/vlans": ("status",),
    "dcim/cables": ("status",),
    "extras/custom-fields": ("type",),
}
# Filters that take the slug of a related object
SLUG_FILTERS = {(DEVICE, "role"), (DEVICE, "site"), ("ipam/vlans", "group")}


class Refused(Exception):
    """HTTP 400 with the message NetBox puts in the body."""


class FakeNetbox(BaseAdapter):
    def __init__(self) -> None:
        super().__init__()
        self.rows: dict[str, dict[int, dict]] = {endpoint: {} for endpoint in DEFAULTS}
        self.last_id = 0
        self.fail_on: Callable[[str, str], bool] = lambda method, path: False

    # --- HTTP ---------------------------------------------------------------------------------------

    def send(self, request: PreparedRequest, **kwargs: Any) -> Response:
        assert request.url and request.method
        parts = urlsplit(request.url)
        path = parts.path.removeprefix("/api/").strip("/")
        body = json.loads(request.body) if request.body else None
        if self.fail_on(request.method, path):
            status, result = 500, {"error": "injected failure"}
        else:
            try:
                status, result = self._handle(request.method, path, parse_qsl(parts.query), body)
            except Refused as exc:
                status, result = 400, {"detail": str(exc)}
        response = Response()
        response.status_code = status
        response._content = b"" if result is None else json.dumps(result).encode()
        response.headers["Content-Type"] = "application/json"
        response.request, response.url = request, request.url
        response.reason = "injected" if status == 500 else ""
        return response

    def close(self) -> None:
        pass

    def _handle(self, method: str, path: str, query: list[tuple[str, str]], body: Any) -> tuple[int, Any]:
        segments = path.split("/")
        endpoint = "/".join(segments[:2])
        assert endpoint in self.rows, f"FakeNetbox does not know {endpoint}"
        if len(segments) == 2:
            if method == "POST":
                if isinstance(body, list):
                    return 201, [self._show(endpoint, self.create(endpoint, item)) for item in body]
                return 201, self._show(endpoint, self.create(endpoint, body))
            assert method == "GET", f"FakeNetbox does not support {method} {path}"
            return self._list(endpoint, query)
        row = self.rows[endpoint].get(int(segments[2]))
        if row is None:
            return 404, {"detail": "Not found."}
        if segments[3:] == ["available-ips"]:
            return self._available_ips(row, method, body)
        assert len(segments) == 3, f"FakeNetbox does not know {path}"
        if method == "PATCH":
            self._update(endpoint, row, body)
        elif method == "DELETE":
            self._delete(endpoint, row["id"])
            return 204, None
        return 200, self._show(endpoint, row)

    def _list(self, endpoint: str, query: list[tuple[str, str]]) -> tuple[int, dict]:
        filters: dict[str, set[str]] = {}
        for key, value in query:
            if key not in ("limit", "offset", "brief"):
                filters.setdefault(key, set()).add(value)
        rows = [r for r in self.rows[endpoint].values() if all(self._match(endpoint, r, *f) for f in filters.items())]
        return 200, {
            "count": len(rows),
            "next": None,
            "previous": None,
            "results": [self._show(endpoint, r) for r in rows],
        }

    def _available_ips(self, prefix: dict, method: str, body: Any) -> tuple[int, Any]:
        network = ip_network(prefix["prefix"])
        used = {ip_interface(ip["address"]).ip for ip in self.rows[IP].values()}
        free = (f"{host}/{network.prefixlen}" for host in network.hosts() if host not in used)
        if method == "GET":
            return 200, [{"family": network.version, "address": address, "vrf": None} for address in free]
        address = next(free, None)
        if address is None:
            return 409, {"detail": "Insufficient resources are available"}
        return 201, self._show(IP, self.create(IP, {**body, "address": address}))

    # --- filters and representation -------------------------------------------------------------------

    def _match(self, endpoint: str, row: dict, key: str, values: set[str]) -> bool:
        relations = RELATIONS.get(endpoint, {})
        if (endpoint, key) in SLUG_FILTERS:
            related = self.rows[relations[key]].get(row[key])
            return bool(related) and related["slug"] in values
        if key == "site_id" and endpoint == "extras/config-contexts":
            return not row["sites"] or bool({str(s) for s in row["sites"]} & values)
        if key.endswith("_id") and key.removesuffix("_id") in relations:
            return str(row[key.removesuffix("_id")]) in values
        assert key in row or key in ("id", "name", "slug"), f"FakeNetbox does not know filter {key} on {endpoint}"
        return str(row.get(key)) in values

    def _url(self, endpoint: str, row_id: int) -> str:
        return f"http://netbox:8080/api/{endpoint}/{row_id}/"

    def _brief(self, endpoint: str, row_id: int | None) -> dict | None:
        if row_id is None:
            return None
        row = self.rows[endpoint][row_id]
        fields = {k: row[k] for k in ("name", "slug", "model", "address", "label") if k in row}
        display = next(iter(fields.values()), str(row_id))
        return {"id": row_id, "url": self._url(endpoint, row_id), "display": display, **fields}

    def _show(self, endpoint: str, row: dict) -> dict:
        shown = copy.deepcopy(row)
        shown["url"] = self._url(endpoint, row["id"])
        shown["display"] = str(row.get("name") or row.get("model") or row.get("address") or row["id"])
        for field, target in RELATIONS.get(endpoint, {}).items():
            shown[field] = self._brief(target, row.get(field))
        for field in CHOICES.get(endpoint, ()):
            if shown.get(field) is not None:
                shown[field] = {"value": shown[field], "label": str(shown[field]).capitalize()}
        if endpoint == DEVICE:
            shown["tags"] = [self._brief("extras/tags", tag) for tag in row["tags"]]
            names = [f["name"] for f in self.rows["extras/custom-fields"].values() if DEVICE_TYPE in f["object_types"]]
            shown["custom_fields"] = {name: row["custom_fields"].get(name) for name in names}
        if endpoint == INTERFACE:
            shown["cable"] = self._brief("dcim/cables", row["cable"])
        return shown

    # --- writes -----------------------------------------------------------------------------------------

    def _resolve(self, endpoint: str, value: Any) -> int | None:
        """A related object is given by id or by attributes, e.g. {"slug": "junos"}."""
        if value is None:
            return None
        if isinstance(value, dict):
            found = [r["id"] for r in self.rows[endpoint].values() if all(r.get(k) == v for k, v in value.items())]
            if len(found) != 1:
                raise Refused(f"Related object not found using the provided attributes: {value}")
            return found[0]
        if int(value) not in self.rows[endpoint]:
            raise Refused(f"Related object not found using the provided numeric ID: {value}")
        return int(value)

    def _clean(self, endpoint: str, data: dict) -> dict:
        cleaned = dict(data)
        for field, target in RELATIONS.get(endpoint, {}).items():
            if field in cleaned:
                cleaned[field] = self._resolve(target, cleaned[field])
        if "tags" in cleaned:
            cleaned["tags"] = [self._resolve("extras/tags", tag) for tag in cleaned["tags"]]
        if endpoint == DEVICE:
            known = {f["name"] for f in self.rows["extras/custom-fields"].values()}
            if unknown := set(cleaned.get("custom_fields", {})) - known:
                raise Refused(f"Unknown field name '{unknown.pop()}' in custom field data.")
        return cleaned

    def _check(self, endpoint: str, row: dict) -> None:
        for field in REQUIRED.get(endpoint, ()):
            if row.get(field) in (None, ""):
                raise Refused(f"{field}: This field is required.")
        for fields in UNIQUE.get(endpoint, ()):
            key = [row.get(f) for f in fields]
            if None in key:
                continue
            if any(o["id"] != row["id"] and [o.get(f) for f in fields] == key for o in self.rows[endpoint].values()):
                raise Refused(f"{endpoint}: {', '.join(fields)} {key} already exists")
        if endpoint == DEVICE and row["primary_ip4"]:
            ip = self.rows[IP][row["primary_ip4"]]
            interface = self.rows[INTERFACE].get(ip["assigned_object_id"])
            if interface is None or interface["device"] != row["id"]:
                raise Refused(f"The specified IP address ({ip['address']}) is not assigned to this device.")

    def create(self, endpoint: str, data: dict) -> dict:
        self.last_id += 1
        row = {**copy.deepcopy(DEFAULTS[endpoint]), **self._clean(endpoint, data), "id": self.last_id}
        cable_ends = [t for side in "ab" for t in row.get(f"{side}_terminations", [])] if "cables" in endpoint else []
        if endpoint == IP and "/" not in row["address"]:
            row["address"] += "/32"
        self._check(endpoint, row)
        for end in cable_ends:
            if self.rows[INTERFACE][end["object_id"]]["cable"]:
                raise Refused(f"Duplicate termination found for dcim.interface {end['object_id']}")
        self.rows[endpoint][row["id"]] = row
        for end in cable_ends:
            self.rows[INTERFACE][end["object_id"]]["cable"] = row["id"]
        if endpoint == DEVICE:
            for template in list(self.rows["dcim/interface-templates"].values()):
                if template["device_type"] == row["device_type"]:
                    self.create(INTERFACE, {"device": row["id"], "name": template["name"], "type": template["type"]})
        return row

    def _update(self, endpoint: str, row: dict, data: dict) -> None:
        changes = self._clean(endpoint, data)
        if "custom_fields" in changes:
            changes["custom_fields"] = row["custom_fields"] | changes["custom_fields"]
        changed = {**row, **changes}
        if endpoint == IP and changed["assigned_object_id"] != row["assigned_object_id"]:
            if any(d["primary_ip4"] == row["id"] for d in self.rows[DEVICE].values()):
                raise Refused("Cannot reassign IP address while it is designated as the primary IP")
        self._check(endpoint, changed)
        row.update(changed)

    def _delete(self, endpoint: str, row_id: int) -> None:
        del self.rows[endpoint][row_id]
        if endpoint == IP:
            for device in self.rows[DEVICE].values():
                if device["primary_ip4"] == row_id:
                    device["primary_ip4"] = None
        if endpoint in (INTERFACE, "dcim/cables"):
            field = "lag" if endpoint == INTERFACE else "cable"
            for interface in self.rows[INTERFACE].values():
                if interface[field] == row_id:
                    interface[field] = None


DEVICE_TYPE = "dcim.device"  # object type of a device in custom fields
