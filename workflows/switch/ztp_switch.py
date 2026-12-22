"""Zero Touch Provisioning of a planned campus switch.

Phase 1 happens without the orchestrator: a factory-default Junos switch DHCP-boots on the ZTP VLAN, CNaaS
dhcpd hands out option 43 pointing at ``templates/junos/dhcp-init.j2``, the switch commits that generic
bootstrap config and CNaaS discovers it (state DISCOVERED).

Phase 2 is this workflow, started from the NMS "Discovered" list (or the subscription page):
serial check -> hand the management IP from NetBox to CNaaS -> device_initcheck (LLDP vs topology)
-> device_init (hostname, device type, mgmt VLAN/IP) -> wait until MANAGED -> management IP equals NetBox
-> NetBox active + facts -> subscription ACTIVE.

``adopt_existing`` handles brownfield/pre-staged switches (typically the first core pair): the device is
registered in CNaaS directly as MANAGED on its NetBox management IP instead of going through ZTP.
"""

from orchestrator.core.forms import FormPage
from orchestrator.core.types import SubscriptionLifecycle
from orchestrator.core.workflow import StepList, begin, conditional, step
from orchestrator.core.workflows.steps import set_status
from orchestrator.core.workflows.utils import modify_workflow
from pydantic import ConfigDict

from products.product_blocks.switch import SwitchBlockProvisioning
from products.product_types.switch import Switch, SwitchProvisioning
from pydantic_forms.types import FormGenerator, State, UUIDstr
from services import campus_ipam, cnaas_client, netbox
from settings import settings
from workflows.switch.shared import regenerate_cnaas_settings


def initial_input_form_generator(subscription_id: UUIDstr) -> FormGenerator:
    subscription = SwitchProvisioning.from_subscription(subscription_id)
    discovered = cnaas_client.discovered_devices()
    match = next(
        (d for d in discovered if subscription.switch.serial and d.get("serial") == subscription.switch.serial), None
    )

    class ZtpForm(FormPage):
        model_config = ConfigDict(title=f"ZTP {subscription.switch.switch_name}")

        adopt_existing: bool = False
        cnaas_device_id: int | None = match["id"] if match else None

    user_input = yield ZtpForm
    data = user_input.model_dump()
    if subscription.switch.role == "core" and not data["adopt_existing"]:
        raise ValueError("A core switch cannot use ZTP: pre-stage it and choose adopt_existing")
    if not data["adopt_existing"] and data["cnaas_device_id"] is None:
        raise ValueError("Select the discovered CNaaS device id, or choose adopt_existing")
    return data


ztp = conditional(lambda state: not state["adopt_existing"])
adopt = conditional(lambda state: state["adopt_existing"])
is_core = conditional(lambda state: state["subscription"]["switch"]["role"] == "core")


def planned_mgmt_ip(block: SwitchBlockProvisioning) -> str:
    if block.mgmt_ipam_id is None:
        raise ValueError(
            f"{block.switch_name} has no management IP in NetBox, terminate it and run create_switch again"
        )
    return campus_ipam.host_ip(block.mgmt_ipam_id)


@step("Check discovered device matches the planned switch")
def check_discovered_device(subscription: SwitchProvisioning, cnaas_device_id: int) -> State:
    device = cnaas_client.get_device_by_id(cnaas_device_id) or {
        "state": "DISCOVERED",
        "serial": subscription.switch.serial,
    }
    if device["state"] != "DISCOVERED":
        raise ValueError(f"CNaaS device {cnaas_device_id} is {device['state']}, expected DISCOVERED")
    serial = device.get("serial")
    if subscription.switch.serial and serial and serial.upper() != subscription.switch.serial.upper():
        raise ValueError(f"Serial mismatch: planned {subscription.switch.serial}, discovered {serial}")
    if serial and not subscription.switch.serial:
        subscription.switch.serial = serial
    return {"subscription": subscription, "discovered_device": device}


def prepare_init(block: SwitchBlockProvisioning, cnaas_device_id: int) -> int:
    """Hand the management IP to CNaaS and return the id of the discovered device to init."""
    device_id = cnaas_device_id
    if cnaas_client.enabled():
        if not block.serial:
            raise ValueError(f"CNaaS reported no serial for device {cnaas_device_id}")
        device = cnaas_client.find_discovered(block.serial)
        if device is None:
            raise ValueError(f"No DISCOVERED device with serial {block.serial} in CNaaS")
        device_id = device["id"]
    cnaas_client.prepare_replace(block.switch_name, block.cnaas_device_type, planned_mgmt_ip(block))
    return device_id


@step("Prepare CNaaS device with the management IP from NetBox")
def prepare_cnaas_device(subscription: SwitchProvisioning, cnaas_device_id: int) -> State:
    return {
        "cnaas_device_id": prepare_init(subscription.switch, cnaas_device_id),
        "planned_mgmt_ip": planned_mgmt_ip(subscription.switch),
    }


@step("CNaaS init check (LLDP neighbours)")
def init_check(subscription: SwitchProvisioning, cnaas_device_id: int) -> State:
    result = cnaas_client.init_check(
        cnaas_device_id, subscription.switch.switch_name, subscription.switch.cnaas_device_type
    )
    if not result.get("compatible", False):
        raise ValueError(f"Init check failed, fix cabling/NetBox and retry: {result}")
    return {"init_check": result}


@step("CNaaS device init")
def init_device(subscription: SwitchProvisioning, cnaas_device_id: int) -> State:
    """A retry runs only this step again, so it starts from whatever the previous attempt left in CNaaS."""
    block = subscription.switch
    current = cnaas_client.get_device(block.switch_name)
    ours = bool(current and block.serial and (current.get("serial") or "").upper() == block.serial.upper())
    if not (ours and current["state"] == "MANAGED"):
        # In state INIT the device only waits for the connectivity check, which this call schedules again
        in_progress = ours and current["state"] == "INIT"
        device_id = current["id"] if in_progress else prepare_init(block, cnaas_device_id)
        cnaas_client.wait_for_job(cnaas_client.init_device(device_id, block.switch_name, block.cnaas_device_type))
    device = cnaas_client.wait_for_state(block.switch_name, "MANAGED")
    # The switch continues under the id of the prepared device, not under the id it was discovered with
    block.cnaas_device_id = device.get("id", cnaas_device_id)
    return {"subscription": subscription, "cnaas_device": device}


@step("Register pre-staged switch in CNaaS as MANAGED")
def adopt_device(subscription: SwitchProvisioning) -> State:
    block = subscription.switch
    existing = cnaas_client.get_device(block.switch_name)
    if existing:
        device_id = existing["id"]
    else:
        infra_ip = campus_ipam.host_ip(block.loopback_ipam_id) if block.loopback_ipam_id else None
        device_id = cnaas_client.add_device(
            block.switch_name, block.cnaas_device_type, block.serial, planned_mgmt_ip(block), "MANAGED", infra_ip
        )
    cnaas_client.wait_for_job(cnaas_client.update_facts(block.switch_name))
    block.cnaas_device_id = device_id
    return {"subscription": subscription, "cnaas_device": cnaas_client.get_device(block.switch_name)}


@step("Check management IP against NetBox")
def check_mgmt_ip(subscription: SwitchProvisioning) -> State:
    planned = planned_mgmt_ip(subscription.switch)
    if not cnaas_client.enabled():
        return {"mgmt_ip": planned}
    device = cnaas_client.get_device(subscription.switch.switch_name) or {}
    if device.get("management_ip") != planned:
        raise ValueError(f"CNaaS uses management IP {device.get('management_ip')}, NetBox reserved {planned}")
    return {"mgmt_ip": planned}


@step("Activate device in NetBox")
def update_netbox(subscription: SwitchProvisioning, cnaas_device: dict | None = None) -> State:
    block = subscription.switch
    device = netbox.get_device(id=block.ims_id)
    device.status = "active"
    device.primary_ip4 = block.mgmt_ipam_id
    if block.serial:
        device.serial = block.serial
    device.custom_fields["os_version"] = (cnaas_device or {}).get("os_version")
    device.save()
    return {"subscription": subscription}


@step("Pair core switches in a CNaaS mgmtdomain")
def ensure_mgmtdomain(subscription: SwitchProvisioning) -> State:
    """Both core switches together host the management VLAN gateway that access switches init into."""
    if cnaas_client.get_mgmtdomains():
        return {"mgmtdomain": "already present"}
    peers = [
        d["hostname"]
        for d in cnaas_client.get_devices(device_type="DIST", state="MANAGED")
        if d["hostname"] != subscription.switch.switch_name
    ]
    if not peers and cnaas_client.enabled():
        return {"mgmtdomain": "waiting for second core switch"}
    peer = peers[0] if peers else "mock-core"
    mgmtdomain_id = cnaas_client.add_mgmtdomain(
        peer,
        subscription.switch.switch_name,
        settings.CAMPUS_MGMT_VLAN,
        campus_ipam.gateway(),
        "campus management",
    )
    return {"mgmtdomain": mgmtdomain_id}


@step("Activate subscription")
def activate(subscription: SwitchProvisioning) -> State:
    return {"subscription": Switch.from_other_lifecycle(subscription, SubscriptionLifecycle.ACTIVE)}


@modify_workflow(initial_input_form=initial_input_form_generator)
def ztp_switch() -> StepList:
    return (
        begin
        >> ztp(check_discovered_device)
        >> ztp(prepare_cnaas_device)
        >> ztp(init_check)
        >> ztp(init_device)
        >> adopt(adopt_device)
        >> check_mgmt_ip
        >> update_netbox
        >> is_core(ensure_mgmtdomain)
        >> activate
        >> set_status(SubscriptionLifecycle.ACTIVE)
        >> regenerate_cnaas_settings
    )
