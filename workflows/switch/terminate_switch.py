"""Remove a campus switch from CNaaS (optionally factory-default it) and decommission it in NetBox.

The NetBox device stays, because the hardware is still in the rack. An engineer deletes it after removing the switch.
"""

from typing import Annotated

from orchestrator.core.domain.base import SubscriptionModel
from orchestrator.core.forms import FormPage
from orchestrator.core.workflow import StepList, begin, step
from orchestrator.core.workflows.utils import terminate_workflow
from pydantic import Field

from pydantic_forms.types import InputForm, State, UUIDstr
from pydantic_forms.validators import DisplaySubscription
from services import campus_ipam, cnaas_client, netbox
from workflows.switch.shared import lock_campus, regenerate_cnaas_settings


def terminate_initial_input_form_generator(subscription_id: UUIDstr) -> InputForm:
    SubscriptionId = Annotated[DisplaySubscription, Field(subscription_id)]

    class TerminateForm(FormPage):
        subscription_id: SubscriptionId
        factory_default: bool = False

    return TerminateForm


@step("Remove device from CNaaS")
def remove_from_cnaas(subscription_id: UUIDstr, factory_default: bool) -> State:
    # Load by id so both ACTIVE and PROVISIONING (never ZTP'd) switches can be terminated
    subscription = SubscriptionModel.from_subscription(subscription_id)
    device = cnaas_client.get_device(subscription.switch.hostname)
    if device:
        # Only a MANAGED switch can be erased; an UNMANAGED device may be just the placeholder of ztp_switch
        erase = factory_default and device["state"] == "MANAGED"
        cnaas_client.wait_for_job(cnaas_client.delete_device(device["id"], factory_default=erase))
    return {"cnaas_removed": bool(device)}


@step("Decommission device in NetBox")
def decommission_in_netbox(subscription_id: UUIDstr) -> State:
    subscription = SubscriptionModel.from_subscription(subscription_id)
    block = subscription.switch
    device = netbox.get_device(id=block.netbox_device_id)
    if device:
        device.status = "decommissioning"
        device.tags = [{"id": tag.id} for tag in device.tags if tag.slug != netbox.MANAGED_TAG]
        device.save()
    if block.mgmt_ipv4_ipam_id:
        lock_campus()
        campus_ipam.release_mgmt_ip(block.mgmt_ipv4_ipam_id)
    if block.loopback_ipam_id and block.loopback_ipam_id != block.mgmt_ipv4_ipam_id:
        netbox.delete_ip_address(id=block.loopback_ipam_id)
    return {"netbox_status": "decommissioning" if device else "missing"}


@terminate_workflow(initial_input_form=terminate_initial_input_form_generator)
def terminate_switch() -> StepList:
    return begin >> remove_from_cnaas >> decommission_in_netbox >> regenerate_cnaas_settings
