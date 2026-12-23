"""Management addresses: NetBox decides them and CNaaS has to use them. Runs against in-memory fakes."""

from ipaddress import IPv4Interface, IPv4Network
from pathlib import Path
from types import SimpleNamespace as NS

import pytest
from jinja2 import Environment, FileSystemLoader, UndefinedError

from services import campus_ipam, cnaas_client, netbox
from settings import settings
from workflows.switch import terminate_switch, ztp_switch

TEMPLATES = Path(__file__).parents[2] / "cnaas" / "templates" / "junos"


class FakeIp(NS):
    def update(self, data):
        # NetBox refuses this for the primary IP of a device; the fake refuses it always
        assert not self.assigned_object_id, "Cannot reassign IP address"
        self.__dict__.update(data)


class FakeIpam:
    """The parts of NetBox IPAM that campus_ipam uses."""

    def __init__(self):
        self.ips: dict[int, FakeIp] = {}
        self.last_id = 0
        self.ip_addresses = self.available_ips = self

    def create(self, data=None, **kwargs):
        fields = {"assigned_object_id": None, **(data or {}), **kwargs}
        if "address" not in fields:
            used = {ip.address for ip in self.ips.values()}
            hosts = (f"{h}/24" for h in IPv4Network(settings.CAMPUS_MGMT_PREFIX).hosts())
            fields["address"] = next(h for h in hosts if h not in used)
        self.last_id += 1
        ip = FakeIp(id=self.last_id, **fields)
        self.ips[ip.id] = ip
        return ip

    def get(self, **lookup):
        return next((ip for ip in self.ips.values() if all(getattr(ip, k) == v for k, v in lookup.items())), None)


@pytest.fixture
def ipam(monkeypatch):
    fake = FakeIpam()
    monkeypatch.setattr(netbox, "api", NS(ipam=fake))
    monkeypatch.setattr(netbox, "get_ip_address", fake.get)
    monkeypatch.setattr(netbox, "get_ip_prefix", lambda **kw: fake)
    monkeypatch.setattr(netbox, "delete_ip_address", lambda id: fake.ips.pop(id))
    return fake


class FakeCnaas:
    """CNaaS-NMS device table with the replace_hostname behaviour of v1.9.0."""

    def __init__(self, monkeypatch):
        self.devices: dict[int, dict] = {}
        self.next_id = 1
        self.fail_init = False
        self.ignore_planned_ip = False
        monkeypatch.setattr(settings, "CNAAS_ENABLED", True)
        monkeypatch.setattr(cnaas_client, "_request", self.request)

    def add(self, **fields) -> int:
        device_id, self.next_id = self.next_id, self.next_id + 1
        self.devices[device_id] = {"id": device_id, "management_ip": None, "serial": None, **fields}
        return device_id

    def by_name(self, hostname):
        return next((d for d in self.devices.values() if d["hostname"] == hostname), None)

    def request(self, method, path, json=None, params=None):
        parts = path.strip("/").split("/")
        if method == "GET" and parts[0] == "devices":
            state = params["filter[state]"]
            return {"data": {"devices": [d for d in self.devices.values() if d["state"] == state]}}
        if method == "GET" and parts[0] == "device":
            device = self.devices.get(int(parts[1])) if parts[1].isdigit() else self.by_name(parts[1])
            if device is None:
                raise cnaas_client.CnaasNotFound("Device not found")
            return {"data": {"devices": [dict(device)]}}
        if method == "GET" and parts[0] == "job":
            status = "EXCEPTION" if self.fail_init else "FINISHED"
            return {"data": {"jobs": [{"id": 1, "status": status, "exception": "init failed"}]}}
        if method == "POST" and parts[0] == "device":
            return {"data": {"added_device": {"id": self.add(**json)}}}
        if method == "PUT" and parts[0] == "device":
            self.devices[int(parts[1])].update(json)
            return {"data": {}}
        if method == "POST" and parts[0] == "device_update_facts":
            return {"job_id": 1}
        if method == "POST" and parts[0] == "device_init":
            self.init(int(parts[1]), json)
            return {"job_id": 1}
        raise AssertionError(f"unexpected call {method} {path}")

    def init(self, device_id, json):
        assert json["replace_hostname"] is True
        new, target = self.devices[device_id], self.by_name(json["hostname"])
        if new["state"] == "INIT":  # only the connectivity check is scheduled again
            new["state"] = "MANAGED"
            return
        assert new["state"] == "DISCOVERED" and target["state"] == "UNMANAGED"
        del self.devices[device_id]
        target["serial"] = new["serial"]
        if self.fail_init:
            target.update(hostname=new["hostname"], state="DISCOVERED", management_ip=None)
        else:
            target["state"] = "MANAGED"
            if self.ignore_planned_ip:
                target["management_ip"] = "10.100.0.99"


@pytest.fixture
def cnaas(monkeypatch):
    return FakeCnaas(monkeypatch)


def planned_switch(ipam, role="dist", serial="ABC123"):
    campus_ipam.reserve_fixed_addresses()
    ip = campus_ipam.allocate_mgmt_ip(role, 77, "sw1")
    return NS(
        switch=NS(
            hostname="sw1",
            role=role,
            serial=serial,
            netbox_device_id=5,
            mgmt_ipv4_ipam_id=ip.id,
            loopback_ipam_id=None,
            cnaas_device_id=None,
            cnaas_device_type=cnaas_client.CNAAS_DEVICE_TYPE[role],
        )
    )


def run(step, *args, **kwargs):
    """Call the function behind a WFO step, without process or database."""
    func = step
    while hasattr(func, "__wrapped__"):
        func = func.__wrapped__
    return func(*args, **kwargs)


# --- NetBox ------------------------------------------------------------------------------------------


def test_fixed_addresses_are_reserved_once(ipam):
    assert campus_ipam.reserve_fixed_addresses() == [f"10.100.0.{i}/24" for i in range(1, 6)]
    assert campus_ipam.reserve_fixed_addresses() == []
    assert ipam.get(address="10.100.0.1/24").role == "vrrp"


def test_gateway_in_use_is_reported(ipam):
    ipam.create(address="10.100.0.1/24", assigned_object_id=3)
    with pytest.raises(ValueError, match="VRRP gateway"):
        campus_ipam.reserve_fixed_addresses()


def test_allocation_per_role(ipam):
    campus_ipam.reserve_fixed_addresses()
    got = [campus_ipam.allocate_mgmt_ip(role, 10 + i, f"sw{i}").address for i, role in enumerate(["dist", "core"] * 2)]
    assert got == ["10.100.0.6/24", "10.100.0.2/24", "10.100.0.7/24", "10.100.0.3/24"]


def test_allocation_needs_bootstrap(ipam):
    with pytest.raises(ValueError, match="task_bootstrap_campus"):
        campus_ipam.allocate_mgmt_ip("dist", 1, "sw1")


def test_core_addresses_run_out(ipam):
    campus_ipam.reserve_fixed_addresses()
    for i in range(4):
        campus_ipam.allocate_mgmt_ip("core", 10 + i, f"core{i}")
    with pytest.raises(ValueError, match="No management address left"):
        campus_ipam.allocate_mgmt_ip("core", 20, "core5")


def test_released_core_address_stays_reserved(ipam):
    campus_ipam.reserve_fixed_addresses()
    core, dist = (campus_ipam.allocate_mgmt_ip(role, 1, role) for role in ("core", "dist"))
    campus_ipam.release_mgmt_ip(core.id)
    campus_ipam.release_mgmt_ip(dist.id)
    released = ipam.get(address=core.address)
    assert (released.status, released.assigned_object_id) == ("reserved", None)
    assert dist.id not in ipam.ips


# --- ztp_switch --------------------------------------------------------------------------------------


def test_new_switch_gets_the_netbox_address(ipam, cnaas):
    sub = planned_switch(ipam)
    discovered = cnaas.add(hostname="mac-1", state="DISCOVERED", serial="ABC123")
    prepared = run(ztp_switch.prepare_cnaas_device, sub, discovered)
    assert prepared == {"cnaas_device_id": discovered, "planned_mgmt_ip": "10.100.0.6"}
    assert cnaas.by_name("sw1")["state"] == "UNMANAGED"

    result = run(ztp_switch.init_device, sub, discovered)
    assert result["cnaas_device"]["management_ip"] == "10.100.0.6"
    assert sub.switch.cnaas_device_id == cnaas.by_name("sw1")["id"] != discovered
    assert run(ztp_switch.check_mgmt_ip, sub) == {"mgmt_ip": "10.100.0.6"}


def test_retry_after_failed_init(ipam, cnaas):
    sub = planned_switch(ipam)
    discovered = cnaas.add(hostname="mac-1", state="DISCOVERED", serial="abc123")
    cnaas.fail_init = True
    with pytest.raises(cnaas_client.CnaasError, match="init failed"):
        run(ztp_switch.init_device, sub, discovered)
    assert discovered not in cnaas.devices and cnaas.by_name("sw1") is None

    cnaas.fail_init = False
    run(ztp_switch.init_device, sub, discovered)  # WFO retries with the old, now unknown id
    assert run(ztp_switch.check_mgmt_ip, sub) == {"mgmt_ip": "10.100.0.6"}


@pytest.mark.parametrize("state", ["INIT", "MANAGED"])
def test_retry_continues_a_running_init(ipam, cnaas, state):
    sub = planned_switch(ipam)
    device_id = cnaas.add(hostname="sw1", state=state, serial="ABC123", management_ip="10.100.0.6")
    run(ztp_switch.init_device, sub, 99)
    assert sub.switch.cnaas_device_id == device_id
    assert len(cnaas.devices) == 1


def test_other_managed_device_is_never_replaced(ipam, cnaas):
    sub = planned_switch(ipam)
    cnaas.add(hostname="sw1", state="MANAGED", serial="OTHER")
    discovered = cnaas.add(hostname="mac-1", state="DISCOVERED", serial="ABC123")
    with pytest.raises(cnaas_client.CnaasError, match="sw1 is MANAGED"):
        run(ztp_switch.init_device, sub, discovered)


def test_different_address_stops_the_workflow(ipam, cnaas):
    sub = planned_switch(ipam)
    discovered = cnaas.add(hostname="mac-1", state="DISCOVERED", serial="ABC123")
    cnaas.ignore_planned_ip = True
    run(ztp_switch.init_device, sub, discovered)
    with pytest.raises(ValueError, match="10.100.0.99, NetBox reserved 10.100.0.6"):
        run(ztp_switch.check_mgmt_ip, sub)


def test_adopted_core_gets_both_addresses(ipam, cnaas):
    sub = planned_switch(ipam, role="core")
    sub.switch.loopback_ipam_id = ipam.create(address="10.100.255.1/32").id
    run(ztp_switch.adopt_device, sub)
    device = cnaas.by_name("sw1")
    assert (device["management_ip"], device["infra_ip"]) == ("10.100.0.2", "10.100.255.1")
    assert (device["device_type"], device["state"]) == ("DIST", "MANAGED")


@pytest.mark.parametrize("state, erased", [("UNMANAGED", False), ("MANAGED", True)])
def test_only_a_managed_switch_is_erased(monkeypatch, cnaas, state, erased):
    cnaas.add(hostname="sw1", state=state)
    calls = []
    monkeypatch.setattr(cnaas_client, "delete_device", lambda _id, factory_default: calls.append(factory_default))
    sub = NS(switch=NS(hostname="sw1"))
    monkeypatch.setattr(terminate_switch.SubscriptionModel, "from_subscription", lambda _id: sub)
    run(terminate_switch.remove_from_cnaas, "id", True)
    assert calls == [erased]


# --- core template -----------------------------------------------------------------------------------


def render_core(**ctx) -> str:
    env = Environment(loader=FileSystemLoader(TEMPLATES), trim_blocks=True, lstrip_blocks=True)
    return env.get_template("core.j2").render(host="core", infra_ip="10.100.255.1", **ctx)


def test_core_pair_shares_the_gateway_with_own_addresses():
    domain = [{"ipv4_gw": campus_ipam.gateway(), "vlan": 100}]
    first, second = (render_core(mgmt_ip=f"10.100.0.{i}", mgmtdomains=domain) for i in (2, 3))
    assert "address 10.100.0.2/24 {" in first and "address 10.100.0.3/24 {" in second
    assert "virtual-address 10.100.0.1;" in first and "virtual-address 10.100.0.1;" in second
    assert "priority 253;" in first and "priority 252;" in second
    assert "address 10.100.255.1/32;" in first
    assert "vlan-id 100;" in first and "l3-interface irb.100;" in first
    assert IPv4Interface(campus_ipam.gateway()).ip == IPv4Network(settings.CAMPUS_MGMT_PREFIX)[1]


def test_core_without_mgmtdomain_is_not_rendered():
    with pytest.raises(UndefinedError):
        render_core(mgmt_ip="10.100.0.2", mgmtdomains=[])
