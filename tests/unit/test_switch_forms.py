"""Hostname convention and rack positions of the create_switch form, and decommissioning in NetBox."""

from types import SimpleNamespace as NS

import pytest

from pydantic_forms.validators import Choice
from services import netbox
from workflows.switch import create_switch, shared, terminate_switch


@pytest.mark.parametrize("hostname, role", [("campus-core-01", "core"), ("campus-access-101", "access")])
def test_hostname_follows_the_convention(hostname, role):
    shared.check_hostname(hostname, "campus", role)


@pytest.mark.parametrize("hostname", ["campus-core-01", "campus-dist-1", "other-dist-01", "campus-dist-01-x", "dist1"])
def test_other_hostnames_are_refused(hostname):
    with pytest.raises(ValueError, match="campus-dist-01"):
        shared.check_hostname(hostname, "campus", "dist")


def fake_rack(monkeypatch, u_height, full_depth, occupied):
    """Rack of 4 units; ``occupied`` maps a face to its occupied half units."""

    def elevation(face):
        return [NS(id=u / 2, occupied=u / 2 in occupied.get(face, ())) for u in range(2, 10)]

    rack = NS(name="r1", elevation=NS(list=elevation))
    monkeypatch.setattr(netbox, "api", NS(dcim=NS(racks=NS(get=lambda _id: rack))))
    device_type = NS(model="EX", u_height=u_height, is_full_depth=full_depth)
    monkeypatch.setattr(netbox, "get_device_type", lambda **kw: device_type)


@pytest.mark.parametrize(
    "u_height, full_depth, occupied, expected",
    [
        (1, True, {}, ["1", "2", "3", "4"]),
        (1, True, {"front": [2, 2.5], "rear": [3, 3.5]}, ["1", "4"]),
        (1, False, {"front": [2, 2.5], "rear": [3, 3.5]}, ["1", "3", "4"]),
        (2, True, {"front": [3, 3.5]}, ["1"]),
    ],
)
def test_free_positions(monkeypatch, u_height, full_depth, occupied, expected):
    fake_rack(monkeypatch, u_height, full_depth, occupied)
    assert [str(p) for p in shared.position_selector(1, 1)] == expected


def test_full_rack_is_reported(monkeypatch):
    fake_rack(monkeypatch, 5, True, {})
    with pytest.raises(ValueError, match="No free position for EX in rack r1"):
        shared.position_selector(1, 1)


def test_terminate_keeps_the_device_in_netbox(monkeypatch):
    saved = []
    device = NS(status="active", tags=[NS(id=1, slug="cnaas-managed"), NS(id=2, slug="keep")])
    device.save = lambda: saved.append((device.status, device.tags))
    released = []
    monkeypatch.setattr(netbox, "get_device", lambda **kw: device)
    monkeypatch.setattr(terminate_switch.campus_ipam, "release_mgmt_ip", released.append)
    monkeypatch.setattr(terminate_switch, "lock_campus", lambda: None)  # needs a database
    sub = NS(switch=NS(netbox_device_id=5, mgmt_ipv4_ipam_id=7, loopback_ipam_id=None))
    monkeypatch.setattr(terminate_switch.SubscriptionModel, "from_subscription", lambda _id: sub)
    step = terminate_switch.decommission_in_netbox
    while hasattr(step, "__wrapped__"):
        step = step.__wrapped__
    step("id")
    assert saved == [("decommissioning", [{"id": 2}])] and released == [7]


def test_create_form_asks_for_the_position_in_the_rack(monkeypatch):
    fake_rack(monkeypatch, 1, False, {"front": [2, 2.5]})
    monkeypatch.setattr(create_switch, "campus_site", lambda: NS(id=1, name="Campus", slug="campus"))
    monkeypatch.setattr(create_switch, "customer_selector", lambda: str)
    monkeypatch.setattr(create_switch, "juniper_type_selector", lambda: Choice("Type", [("3", "3")]))
    monkeypatch.setattr(create_switch, "rack_selector", lambda _site: Choice("Rack", [("7", "7")]))
    monkeypatch.setattr(netbox, "get_device", lambda **kw: None)

    form = create_switch.initial_input_form_generator("switch")
    page = next(form)
    fields = {"customer_id": "c", "site": "Campus", "type_id": "3", "rack_id": "7"}
    with pytest.raises(ValueError, match="campus-dist-01"):
        page(**fields, role="dist", hostname="campus-core-01")
    position_page = form.send(page(**fields, role="dist", hostname="Campus-Dist-01"))
    assert [p.value for p in position_page.model_fields["position"].annotation] == ["1", "3", "4"]
