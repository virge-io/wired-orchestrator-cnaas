import pytest
import yaml
from orchestrator.core.db import ProductTable, db
from orchestrator.core.testing import (
    assert_complete,
    assert_failed,
    assert_suspended,
    resume_workflow,
    run_workflow,
)
from sqlalchemy import select

from db.models import CustomerTable
from products.product_types.corelink import Corelink

CORE, DIST = "campus-core-01", "campus-dist-01"


@pytest.fixture
def switches(campus):
    return campus.adopt(CORE, "SER1"), campus.provision(DIST, "SER2")


@pytest.fixture
def corelink(campus, switches):
    """Active corelink with two members."""
    product = db.session.scalars(select(ProductTable).where(ProductTable.name == "corelink")).one()
    customer = db.session.scalars(select(CustomerTable)).first()
    ports = ["xe-0/2/0", "xe-0/2/1"]
    result, process, log = run_workflow(
        "create_corelink",
        [
            {"product": str(product.product_id)},
            {"customer_id": str(customer.customer_id), "side_a": switches[0], "side_b": switches[1]},
            {"a_ports": ports, "b_ports": ports},
            {},
        ],
    )
    assert_suspended(result)
    result, _ = resume_workflow(process, log, {"confirm": True})
    assert_complete(result)
    return str(result.unwrap()["subscription_id"])


def members(campus, hostname):
    interfaces = campus.api.dcim.interfaces.filter(device_id=campus.device(hostname).id)
    return sorted(i.name for i in interfaces if i.lag and i.lag.name == "ae0")


def modify(corelink, **changes):
    return run_workflow("modify_corelink", [{"subscription_id": corelink}, changes])


def test_create_corelink(campus, corelink):
    assert members(campus, CORE) == members(campus, DIST) == ["xe-0/2/0", "xe-0/2/1"]
    assert campus.api.dcim.cables.count() == 2
    settings_of_core = yaml.safe_load(campus.repo.files()[f"devices/{CORE}/interfaces.yml"])
    assert settings_of_core["interfaces"] == [
        {"name": name, "ifclass": "downlink", "aggregate_id": 0} for name in ("xe-0/2/0", "xe-0/2/1")
    ]
    # Only an ACCESS device detects its uplinks again; both ends get the configuration
    assert [c["hostname"] for c in campus.cnaas.called("/device_update_interfaces")] == [DIST]
    committed = [c["hostname"] for c in campus.cnaas.called("/device_syncto") if not c["dry_run"]]
    assert committed == [CORE, DIST]


def test_modify_corelink_replaces_a_member(campus, corelink):
    first = Corelink.from_subscription(corelink).corelink.members[0]
    result, process, log = modify(
        corelink,
        remove_members=[str(first.subscription_instance_id)],
        add_a_ports=["xe-0/2/2"],
        add_b_ports=["xe-0/2/2"],
    )
    assert_suspended(result)
    result, _ = resume_workflow(process, log, {"confirm": True})
    assert_complete(result)
    expected = sorted({"xe-0/2/0", "xe-0/2/1", "xe-0/2/2"} - {first.a_port_name})
    assert members(campus, CORE) == members(campus, DIST) == expected
    assert campus.api.dcim.cables.count() == 2


def test_validate_corelink(campus, corelink):
    neighbours = {f"xe-0/2/{n}": [{"hostname": f"{DIST}.campus.local", "port": f"xe-0/2/{n}"}] for n in range(2)}
    campus.cnaas.lldp[CORE] = neighbours
    result, _, _ = run_workflow("validate_corelink", {"subscription_id": corelink})
    assert_complete(result)

    neighbours["xe-0/2/1"] = []  # link down
    result, _, _ = run_workflow("validate_corelink", {"subscription_id": corelink})
    assert_failed(result)


def test_terminate_corelink(campus, corelink):
    result, _, _ = run_workflow("terminate_corelink", [{"subscription_id": corelink}, {}])
    assert_complete(result)
    assert members(campus, CORE) == members(campus, DIST) == []
    assert campus.api.dcim.cables.count() == 0
    assert campus.api.dcim.interfaces.get(device_id=campus.device(CORE).id, name="ae0") is None
