import yaml
from orchestrator.core.testing import assert_complete, run_workflow

from settings import settings


def test_bootstrap_fills_an_empty_netbox(campus):
    api = campus.api
    assert {r.slug for r in api.dcim.device_roles.all()} == {"core", "distribution", "access"}
    assert api.dcim.sites.get(slug=settings.CAMPUS_SITE_SLUG)
    vlan = api.ipam.vlans.get(vid=settings.CAMPUS_MGMT_VLAN)
    assert vlan.name == "mgmt" and vlan.group.slug == settings.CAMPUS_SITE_SLUG
    reserved = {str(ip.address): ip.status.value for ip in api.ipam.ip_addresses.all()}
    assert reserved == {f"10.100.0.{n}/24": "reserved" for n in range(1, 6)}
    assert yaml.safe_load(campus.repo.files()["global/base_system.yml"])["domain_name"] == "campus.local"


def test_bootstrap_again_changes_nothing(campus):
    def counts():
        api = campus.api
        endpoints = (api.dcim.device_types, api.dcim.device_roles, api.ipam.vlans, api.ipam.ip_addresses)
        return [e.count() for e in endpoints], campus.repo.commits()

    before = counts()
    result, _, _ = run_workflow("task_bootstrap_campus", {})
    assert_complete(result)
    assert counts() == before
