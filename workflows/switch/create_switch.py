"""Add a new campus switch.

NetBox: planned device (role, type, serial, rack position, subscription_id, tag) + management IP; a core switch also gets
a loopback IP.
CNaaS: the settings repo is regenerated so the new hostname/groups exist before the switch boots.
The subscription stays PROVISIONING until ``ztp_switch`` brings the device to MANAGED.
"""

from orchestrator.core.forms import FormPage
from orchestrator.core.types import SubscriptionLifecycle
from orchestrator.core.workflow import StepList, begin, conditional, step
from orchestrator.core.workflows.steps import store_process_subscription
from orchestrator.core.workflows.utils import create_workflow
from pydantic import ConfigDict, ValidationInfo, field_validator

from products.product_types.switch import SwitchInactive, SwitchProvisioning
from pydantic_forms.types import FormGenerator, State, UUIDstr
from pydantic_forms.validators import Label, read_only_field
from services import campus_ipam, netbox
from services.cnaas_client import CNAAS_DEVICE_TYPE
from services.netbox import MANAGED_TAG, ROLE_SLUGS
from settings import settings
from workflows.shared import create_summary_form, customer_selector
from workflows.switch.shared import (
    RoleChoice,
    campus_site,
    check_hostname,
    juniper_type_selector,
    lock_campus,
    position_selector,
    rack_selector,
    regenerate_cnaas_settings,
)


def initial_input_form_generator(product_name: str) -> FormGenerator:
    campus = campus_site()
    TypeChoice = juniper_type_selector()
    RackChoice = rack_selector(campus.id)

    class CreateSwitchForm(FormPage):
        model_config = ConfigDict(title=product_name)

        customer_id: customer_selector()  # type: ignore[valid-type]
        switch_settings: Label
        site: read_only_field(campus.name)  # type: ignore[valid-type]
        role: RoleChoice  # type: ignore[valid-type]
        hostname: str
        type_id: TypeChoice  # type: ignore[valid-type]
        serial: str | None = None
        rack_id: RackChoice | None = None  # type: ignore[valid-type]

        @field_validator("hostname")
        @classmethod
        def valid_hostname(cls, v: str, info: ValidationInfo) -> str:
            hostname = v.strip().lower()
            if role := info.data.get("role"):  # missing if the role itself is invalid
                check_hostname(hostname, campus.slug, str(role))
            if device := netbox.get_device(name=hostname):
                raise ValueError(f"Device {hostname} already exists in NetBox with status {device.status.value}")
            return hostname

    user_input = yield CreateSwitchForm
    data = user_input.model_dump() | {"position": None}

    if data["rack_id"]:
        PositionChoice = position_selector(int(data["rack_id"]), int(data["type_id"]))

        class PositionForm(FormPage):
            model_config = ConfigDict(title=f"Position of {data['hostname']}")

            position: PositionChoice  # type: ignore[valid-type]

        data |= (yield PositionForm).model_dump()

    yield from create_summary_form(
        data, product_name, ["site", "hostname", "role", "type_id", "serial", "rack_id", "position"]
    )
    return data


@step("Construct subscription model")
def construct_switch_model(
    product: UUIDstr, customer_id: UUIDstr, hostname: str, role: str, type_id: int, serial: str | None
) -> State:
    subscription = SwitchInactive.from_product_id(
        product_id=product, customer_id=customer_id, status=SubscriptionLifecycle.INITIAL
    )
    block = subscription.switch
    block.hostname = hostname
    block.role = str(role)
    block.type_id = int(type_id)
    block.site_id = campus_site().id
    block.serial = serial or None
    block.cnaas_device_type = CNAAS_DEVICE_TYPE[str(role)]
    subscription.description = f"{role} switch {hostname}"
    return {
        "subscription": subscription,
        "subscription_id": subscription.subscription_id,
        "subscription_description": subscription.description,
    }


@step("Create planned device in NetBox")
def create_device_in_netbox(subscription: SwitchInactive, rack_id: str | None, position: str | None) -> State:
    block = subscription.switch
    placement = {"rack": int(rack_id), "position": float(position), "face": "front"} if rack_id and position else {}
    device = netbox.api.dcim.devices.create(
        name=block.hostname,
        role={"slug": ROLE_SLUGS[block.role]},
        device_type=block.type_id,
        site=block.site_id,
        status="planned",
        serial=block.serial or "",
        platform={"slug": "junos"},
        custom_fields={"subscription_id": str(subscription.subscription_id)},
        tags=[{"slug": MANAGED_TAG}],
        **placement,
    )
    block.netbox_device_id = device.id
    return {"subscription": subscription, "netbox_device_id": device.id}


@step("Reserve management IP in NetBox")
def reserve_mgmt_ip(subscription: SwitchInactive) -> State:
    block = subscription.switch
    irb = netbox.create(
        netbox.InterfacePayload(
            device=block.netbox_device_id, name=campus_ipam.irb_name(), type="virtual", enabled=True
        )
    )
    lock_campus()
    ip = campus_ipam.allocate_mgmt_ip(block.role, irb, block.hostname)
    block.mgmt_ipv4_ipam_id = ip.id
    return {"subscription": subscription, "mgmt_ip": str(ip.address)}


@step("Reserve loopback address in NetBox")
def reserve_loopback(subscription: SwitchInactive) -> State:
    block = subscription.switch
    lo = netbox.create(netbox.InterfacePayload(device=block.netbox_device_id, name="lo0", type="virtual", enabled=True))
    prefix = netbox.get_ip_prefix(prefix=settings.CAMPUS_LOOPBACK_PREFIX)
    netbox.skip_network_address(prefix)
    ip = prefix.available_ips.create(
        {
            "description": f"loopback {block.hostname}",
            "assigned_object_type": "dcim.interface",
            "assigned_object_id": lo,
            "dns_name": block.hostname,
        }
    )
    block.loopback_ipam_id = ip.id
    return {"subscription": subscription, "loopback_ip": str(ip.address)}


is_core = conditional(lambda state: state["role"] == "core")


@step("Mark subscription provisioning")
def to_provisioning(subscription: SwitchInactive) -> State:
    return {"subscription": SwitchProvisioning.from_other_lifecycle(subscription, SubscriptionLifecycle.PROVISIONING)}


@create_workflow(initial_input_form=initial_input_form_generator, status=SubscriptionLifecycle.PROVISIONING)
def create_switch() -> StepList:
    return (
        begin
        >> construct_switch_model
        >> store_process_subscription()
        >> create_device_in_netbox
        >> reserve_mgmt_ip
        >> is_core(reserve_loopback)
        >> to_provisioning
        >> regenerate_cnaas_settings
    )
