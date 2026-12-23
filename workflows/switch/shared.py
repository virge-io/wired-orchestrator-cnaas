"""Shared forms and steps for campus switch and corelink workflows."""

import re
from typing import TypeAlias, cast

from orchestrator.core.db import db
from orchestrator.core.types import SubscriptionLifecycle
from orchestrator.core.workflow import step
from sqlalchemy import func, select

from pydantic_forms.types import State
from pydantic_forms.validators import Choice
from services import cnaas_settings, netbox
from settings import settings
from workflows.shared import subscriptions_by_product_type

CAMPUS_LOCK = 0x43616D70  # any fixed number, as long as every process uses the same one
CAMPUS_ROLES = {"core": "Core", "dist": "Distribution", "access": "Access"}


def lock_campus() -> None:
    """Let one step at a time read and then write shared campus state: the settings repo and the management addresses.

    The worker runs several processes at once. Postgres releases the lock when the transaction of the step ends, also
    when the step fails or the worker dies. Call it before the first read, and only inside a step.
    """
    db.session.execute(select(func.pg_advisory_xact_lock(CAMPUS_LOCK)))


def juniper_type_selector() -> type[Choice]:
    types = {str(t.id): t.model for t in netbox.get_device_types() if t.manufacturer.slug == "juniper"}
    return cast(type[Choice], Choice("JuniperTypeEnum", zip(types.keys(), types.items())))


RoleChoice: TypeAlias = cast(type[Choice], Choice("CampusRoleEnum", zip(CAMPUS_ROLES.keys(), CAMPUS_ROLES.items())))


def check_hostname(hostname: str, site_slug: str, role: str) -> None:
    """Hostname convention: {site}-{core|dist|access}-{nn}."""
    if not re.fullmatch(rf"{re.escape(site_slug)}-{role}-\d{{2,}}", hostname) or len(hostname) > 63:
        raise ValueError(f"Hostname must look like {site_slug}-{role}-01")


def rack_selector(site_id: int) -> type[Choice]:
    racks = {str(r.id): r.name for r in netbox.api.dcim.racks.filter(site_id=site_id)}
    return cast(type[Choice], Choice("RackEnum", zip(racks.keys(), racks.items())))


def position_selector(rack_id: int, type_id: int) -> type[Choice]:
    """Positions where a device of this type fits. NetBox counts in half units."""
    device_type = netbox.get_device_type(id=type_id)
    faces = ("front", "rear") if device_type.is_full_depth else ("front",)
    rack = netbox.api.dcim.racks.get(rack_id)
    per_face = [{float(u.id) for u in rack.elevation.list(face=face) if not u.occupied} for face in faces]
    free = set.intersection(*per_face)
    halves = range(int(float(device_type.u_height) * 2))
    fits = [u for u in sorted(free) if u.is_integer() and all(u + h / 2 in free for h in halves)]
    if not fits:
        raise ValueError(f"No free position for {device_type.model} in rack {rack.name}")
    choices = {str(int(u)): f"U{int(u)}" for u in fits}
    return cast(type[Choice], Choice("PositionEnum", zip(choices.keys(), choices.items())))


def switch_selector(enum: str = "SwitchEnum", active_only: bool = False) -> type[Choice]:
    lifecycles = [SubscriptionLifecycle.ACTIVE]
    if not active_only:
        lifecycles.append(SubscriptionLifecycle.PROVISIONING)
    subs = sorted(subscriptions_by_product_type("Switch", lifecycles), key=lambda s: s.description)
    choices = {str(s.subscription_id): s.description for s in subs}
    return cast(type[Choice], Choice(enum, zip(choices.keys(), choices.items())))


def free_interface_selector(device_name: str, enum: str) -> type[Choice]:
    device = netbox.get_device(name=device_name)
    free = [
        i.name
        for i in netbox.get_interfaces(device_id=device.id)
        if i.type.value != "lag"
        and not i.mgmt_only
        and i.cable is None
        and i.lag is None
        and not i.name.startswith(("irb", "lo", "me", "em", "vme"))
    ]
    return cast(type[Choice], Choice(enum, zip(free, free)))


def campus_site():
    site = netbox.get_site(slug=settings.CAMPUS_SITE_SLUG)
    if site is None:
        raise ValueError(f"NetBox site '{settings.CAMPUS_SITE_SLUG}' missing, run task_bootstrap_campus first")
    return site


@step("Regenerate CNaaS settings from NetBox")
def regenerate_cnaas_settings(subscription_description: str | None = None) -> State:
    lock_campus()
    return cnaas_settings.regenerate(subscription_description or "workflow")
