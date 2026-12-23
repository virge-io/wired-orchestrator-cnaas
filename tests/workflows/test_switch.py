import pytest
import yaml
from orchestrator.core.testing import (
    assert_complete,
    assert_failed,
    assert_step_name,
    assert_suspended,
    extract_error,
    resume_workflow,
    run_workflow,
)

from pydantic_forms.exceptions import FormValidationError
from settings import settings


def group_members(campus, name):
    groups = yaml.safe_load(campus.repo.files()["global/groups.yml"])["groups"]
    return next((g["devices"] for g in groups if g["name"] == name), [])


# --- create_switch -----------------------------------------------------------------------------------


def test_create_distribution_switch(campus):
    subscription_id = campus.create("campus-dist-01", "dist", "SER1")

    assert campus.status(subscription_id) == "provisioning"
    device = campus.device("campus-dist-01")
    assert (device.status.value, device.role.slug, device.serial) == ("planned", "distribution", "SER1")
    assert device.custom_fields["subscription_id"] == subscription_id
    assert [t.slug for t in device.tags] == ["cnaas-managed"]
    ip = campus.api.ipam.ip_addresses.get(dns_name="campus-dist-01")
    assert str(ip.address) == "10.100.0.6/24"  # .1 to .5 are reserved
    assert group_members(campus, "DIST") == ["campus-dist-01"]
    assert campus.cnaas.devices == {}  # ztp_switch creates it, just before the init


def test_create_core_switch_gets_a_reserved_address_and_a_loopback(campus):
    campus.create("campus-core-01", "core", "SER1")
    addresses = {str(ip.address) for ip in campus.api.ipam.ip_addresses.filter(dns_name="campus-core-01")}
    assert addresses == {"10.100.0.2/24", "10.100.255.1/24"}


def test_create_switch_in_a_rack(campus):
    if campus.fake:
        pytest.skip("the fake has no rack elevation, test_switch_forms covers the form")
    site = campus.api.dcim.sites.get(slug=settings.CAMPUS_SITE_SLUG)
    rack = campus.api.dcim.racks.create(name="R1", site=site.id, u_height=42)
    product, form, summary = campus.create_input("campus-dist-01", "dist", "SER1", rack_id=str(rack.id))
    result, _, _ = run_workflow("create_switch", [product, form, {"position": "10"}, summary])
    assert_complete(result)
    device = campus.device("campus-dist-01")
    assert (device.rack.id, device.position, device.face.value) == (rack.id, 10.0, "front")


@pytest.mark.parametrize("hostname, role", [("switch1", "dist"), ("campus-core-01", "dist"), ("campus-dist-1", "dist")])
def test_create_switch_rejects_a_hostname_outside_the_convention(campus, hostname, role):
    with pytest.raises(FormValidationError, match="Hostname must look like campus-dist-01"):
        run_workflow("create_switch", campus.create_input(hostname, role, "SER1"))


def test_create_switch_rejects_a_hostname_in_use(campus):
    campus.create("campus-dist-01", "dist", "SER1")
    with pytest.raises(FormValidationError, match="already exists in NetBox with status planned"):
        run_workflow("create_switch", campus.create_input("campus-dist-01", "dist", "SER2"))


# --- ztp_switch --------------------------------------------------------------------------------------


def test_ztp_brings_a_discovered_switch_to_active(campus):
    subscription_id = campus.provision("campus-dist-01", "SER1")

    assert campus.status(subscription_id) == "active"
    device = campus.device("campus-dist-01")
    assert device.status.value == "active"
    assert str(device.primary_ip4.address) == "10.100.0.6/24"
    assert device.custom_fields["os_version"] == "23.4R2"
    in_cnaas = campus.cnaas.device("campus-dist-01")
    assert (in_cnaas["state"], in_cnaas["management_ip"]) == ("MANAGED", "10.100.0.6")
    assert campus.switch(subscription_id).cnaas_device_id == in_cnaas["id"]


def test_ztp_stops_on_another_serial(campus):
    subscription_id = campus.create("campus-dist-01", "dist", "SER1")
    other = campus.cnaas.boot("OTHER")
    result, _, log = run_workflow("ztp_switch", [{"subscription_id": subscription_id}, {"cnaas_device_id": other}])
    assert_failed(result)
    assert_step_name(log, "Check discovered device matches the planned switch")
    assert "Serial mismatch" in extract_error(result)
    assert campus.status(subscription_id) == "provisioning"


def test_ztp_stops_when_the_init_check_fails(campus):
    subscription_id = campus.create("campus-dist-01", "dist", "SER1")
    campus.cnaas.boot("SER1")
    campus.cnaas.init_compatible = False
    result, _, log = run_workflow("ztp_switch", [{"subscription_id": subscription_id}, {}])
    assert_failed(result)
    assert_step_name(log, "CNaaS init check (LLDP neighbours)")
    assert campus.device("campus-dist-01").status.value == "planned"


def test_ztp_can_be_retried_after_a_failed_init(campus):
    subscription_id = campus.create("campus-dist-01", "dist", "SER1")
    campus.cnaas.boot("SER1")
    campus.cnaas.fail_next["device_init"] = 1
    result, process, log = run_workflow("ztp_switch", [{"subscription_id": subscription_id}, {}])
    assert_failed(result)
    assert_step_name(log, "CNaaS device init")

    result, _ = resume_workflow(process, log, {})
    assert_complete(result)
    assert campus.status(subscription_id) == "active"
    assert campus.cnaas.device("campus-dist-01")["management_ip"] == "10.100.0.6"


def test_ztp_stops_when_cnaas_uses_another_address(campus):
    subscription_id = campus.create("campus-dist-01", "dist", "SER1")
    campus.cnaas.boot("SER1")
    campus.cnaas.override_mgmt_ip = "10.100.0.99"
    result, _, log = run_workflow("ztp_switch", [{"subscription_id": subscription_id}, {}])
    assert_failed(result)
    assert_step_name(log, "Check management IP against NetBox")
    assert campus.device("campus-dist-01").primary_ip4 is None
    assert campus.status(subscription_id) == "provisioning"


def test_adopting_the_core_pair_creates_the_management_domain(campus):
    campus.adopt("campus-core-01", "SER1")
    assert campus.cnaas.mgmtdomains == []  # needs both
    campus.adopt("campus-core-02", "SER2")

    domain = campus.cnaas.mgmtdomains[0]
    assert (domain["device_a"], domain["device_b"]) == ("campus-core-01", "campus-core-02")
    assert (domain["vlan"], domain["ipv4_gw"]) == (settings.CAMPUS_MGMT_VLAN, "10.100.0.1/24")
    core = campus.cnaas.device("campus-core-01")
    assert (core["device_type"], core["management_ip"], core["infra_ip"]) == ("DIST", "10.100.0.2", "10.100.255.1")


# --- modify_switch_sync, validate_switch, terminate_switch ----------------------------------------------


def test_sync_commits_only_after_confirmation(campus):
    subscription_id = campus.provision("campus-dist-01", "SER1")
    campus.cnaas.diffs["campus-dist-01"] = "+ set system host-name x"
    result, process, log = run_workflow("modify_switch_sync", [{"subscription_id": subscription_id}, {}])
    assert_suspended(result)
    assert "+ set system host-name x" in result.unwrap()["config_diff"]["campus-dist-01"]
    assert [c["dry_run"] for c in campus.cnaas.called("/device_syncto")] == [True]

    result, _ = resume_workflow(process, log, {"confirm": True})
    assert_complete(result)
    assert [c["dry_run"] for c in campus.cnaas.called("/device_syncto")] == [True, False]


def test_sync_without_confirmation_pushes_nothing(campus):
    subscription_id = campus.provision("campus-dist-01", "SER1")
    _, process, log = run_workflow("modify_switch_sync", [{"subscription_id": subscription_id}, {}])
    with pytest.raises(ValueError, match="not confirmed"):
        resume_workflow(process, log, {"confirm": False})
    assert [c["dry_run"] for c in campus.cnaas.called("/device_syncto")] == [True]


def test_validate_switch(campus):
    subscription_id = campus.provision("campus-dist-01", "SER1")
    result, _, _ = run_workflow("validate_switch", {"subscription_id": subscription_id})
    assert_complete(result)

    campus.cnaas.diffs["campus-dist-01"] = "- set vlans staff"
    result, _, log = run_workflow("validate_switch", {"subscription_id": subscription_id})
    assert_failed(result)
    assert_step_name(log, "Check configuration drift")


def test_terminate_releases_the_address_and_keeps_the_device(campus):
    subscription_id = campus.provision("campus-dist-01", "SER1")
    result, _, _ = run_workflow("terminate_switch", [{"subscription_id": subscription_id}, {"factory_default": True}])
    assert_complete(result)

    assert campus.status(subscription_id) == "terminated"
    device = campus.device("campus-dist-01")
    assert device.status.value == "decommissioning" and device.tags == []
    assert not campus.api.ipam.ip_addresses.get(dns_name="campus-dist-01")
    assert campus.cnaas.devices == {}
    assert group_members(campus, "DIST") == []


def test_terminate_during_an_outage_leaves_nothing_behind_in_cnaas(campus):
    subscription_id = campus.provision("campus-dist-01", "SER1")
    campus.cnaas.down = True
    result, process, log = run_workflow("terminate_switch", [{"subscription_id": subscription_id}, {}])
    assert_failed(result)
    assert_step_name(log, "Remove device from CNaaS")
    assert campus.api.ipam.ip_addresses.get(dns_name="campus-dist-01")

    campus.cnaas.down = False
    result, _ = resume_workflow(process, log, {})
    assert_complete(result)
    assert campus.cnaas.devices == {}


def test_terminate_a_core_switch_reserves_its_address_again(campus):
    subscription_id = campus.adopt("campus-core-01", "SER1")
    result, _, _ = run_workflow("terminate_switch", [{"subscription_id": subscription_id}, {}])
    assert_complete(result)
    ip = campus.api.ipam.ip_addresses.get(address="10.100.0.2/24")
    assert ip.status.value == "reserved" and ip.assigned_object_id is None


def test_terminate_a_switch_that_never_came_up(campus):
    subscription_id = campus.create("campus-dist-01", "dist", None)
    result, _, _ = run_workflow("terminate_switch", [{"subscription_id": subscription_id}, {}])
    assert_complete(result)
    assert campus.status(subscription_id) == "terminated"
