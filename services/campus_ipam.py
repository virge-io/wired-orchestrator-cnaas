"""Management addresses of the campus. NetBox decides every one of them.

The start of the management prefix is fixed and reserved by ``task_bootstrap_campus``:

==============  =======================================================
.1              gateway: VRRP address shared by the core pair
.2 to .5        core switches, one each
from .6         distribution and access switches (first free address)
==============  =======================================================
"""

from ipaddress import IPv4Interface, IPv4Network
from itertools import islice

from services import netbox
from settings import settings

FIXED_ADDRESSES = 5  # CNaaS-NMS skips the same number by default (MGMTDOMAIN_RESERVED_COUNT)


def _network() -> IPv4Network:
    return IPv4Network(settings.CAMPUS_MGMT_PREFIX)


def _fixed() -> list[str]:
    network = _network()
    return [f"{host}/{network.prefixlen}" for host in islice(network.hosts(), FIXED_ADDRESSES)]


def gateway() -> str:
    """Gateway of the management VLAN with prefix length, e.g. 10.100.0.1/24."""
    return _fixed()[0]


def irb_name() -> str:
    return f"irb.{settings.CAMPUS_MGMT_VLAN}"


def reserve_fixed_addresses() -> list[str]:
    """Reserve the gateway and the core addresses in NetBox. Returns the addresses created now."""
    created = []
    for address in _fixed():
        is_gateway = address == gateway()
        existing = netbox.get_ip_address(address=address)
        if existing is None:
            extra = {"role": "vrrp"} if is_gateway else {}
            description = "campus management gateway (VRRP)" if is_gateway else "reserved for a core switch"
            netbox.api.ipam.ip_addresses.create(address=address, status="reserved", description=description, **extra)
            created.append(address)
        elif is_gateway and existing.assigned_object_id:
            raise ValueError(f"{address} must be the VRRP gateway, but NetBox assigned it to an interface")
    return created


def allocate_mgmt_ip(role: str, interface_id: int, hostname: str):
    """Assign a management address to an interface: a reserved one for core, otherwise the first free one."""
    assignment = {
        "status": "active",
        "description": f"mgmt {hostname}",
        "dns_name": hostname,
        "assigned_object_type": "dcim.interface",
        "assigned_object_id": interface_id,
    }
    reserved = [netbox.get_ip_address(address=address) for address in _fixed()]
    if None in reserved:
        raise ValueError("Management addresses are not reserved in NetBox, run task_bootstrap_campus first")
    if role != "core":
        return netbox.get_ip_prefix(prefix=settings.CAMPUS_MGMT_PREFIX).available_ips.create(assignment)
    free = next((ip for ip in reserved[1:] if not ip.assigned_object_id), None)
    if free is None:
        raise ValueError(f"No management address left for core switch {hostname}")
    free.update(assignment)
    return free


def release_mgmt_ip(ip_id: int) -> None:
    """Free a management address. The fixed ones are reserved again, so another role cannot get them."""
    ip = netbox.get_ip_address(id=ip_id)
    is_fixed = ip is not None and str(ip.address) in _fixed()
    # Delete instead of unassign: NetBox refuses to unassign the primary IP of a device
    netbox.delete_ip_address(id=ip_id)
    if is_fixed:
        reserve_fixed_addresses()


def host_ip(ip_id: int) -> str:
    """Address of a NetBox IP without prefix length."""
    return str(IPv4Interface(str(netbox.get_ip_address(id=ip_id).address)).ip)
