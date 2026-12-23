# Campus network with CNaaS-NMS

This guide covers the campus stack: Juniper switches managed by **SUNET CNaaS-NMS**, with **NetBox** as the source of truth and **WFO** for workflows and the NMS GUI. The stack does not use LSO.

```
NetBox (SoT) ──read──▶ WFO workflows ──REST/JWT──▶ CNaaS-NMS API ──NAPALM──▶ Junos
     ▲                     │                          ▲ settings.git  (generated from NetBox by WFO)
     └──write ids/state────┘                          │ templates.git (cnaas/templates/junos)
                     cnaas_dhcpd (option 43) + cnaas_httpd (bootstrap config)
WFO UI /nms ─▶ /api/nms (services/nms_api.py) ─▶ WFO DB + NetBox + CNaaS
```

## Start

```bash
cp .env.campus.example .env                        # set the ZTP VLAN addressing, password hashes, CNAAS_ENABLED=True
COMPOSE_PROFILES=campus docker compose build       # arm64 only: SUNET publishes amd64 images
COMPOSE_PROFILES=campus docker compose up -d
```

If you leave `CNAAS_ENABLED=False`, the orchestrator runs in mock mode and makes no calls to CNaaS. You can still walk through every workflow and the NMS pages end to end.

Workflows run in the `orchestrator-worker` container, so look there for workflow logs. The worker does not reload code: after a change in workflows, products or services, run `docker compose up -d --force-recreate orchestrator-worker`. Finish or abort running processes before you upgrade an existing deployment to this setup.

| Service | Purpose |
|---|---|
| `cnaas-git` | Serves `templates.git`, `etc.git` (the rendered dhcpd.conf) and `settings.git` over `git://` |
| `cnaas-jwt` | One-shot container. Creates the ES256 keypair and a token for WFO and dhcpd |
| `cnaas_api` | CNaaS-NMS API on `127.0.0.1:1443` |
| `cnaas_httpd` | Serves `templates/junos/dhcp-init.j2` to switches during ZTP on `${ZTP_HTTP_BIND}:80` |
| `cnaas_dhcpd` | ISC dhcpd with Juniper option 43. Uses host networking, because it must see the ZTP VLAN |
| `cnaas_postgres`, `cnaas_redis` | CNaaS state |

## Day-0 runbook

1. Run the **Bootstrap campus** task. It creates in NetBox the Juniper device types (with interfaces), the core/distribution/access roles, the tag `cnaas-managed`, the campus site, the mgmt and loopback prefixes, the fixed management addresses, the mgmt VLAN, the custom fields and the `cnaas_base_system` config context. Then it generates the settings repo.
2. Edit NTP, DNS, syslog and users in the NetBox config context `cnaas-base-system-campus`, then run **Regenerate CNaaS settings**.
3. **Core pair** (no ZTP): run `create_switch` with role core. The process shows the management IP. Put a minimal config on the switch: that address on `irb.<mgmt VLAN>`, the mgmt VLAN on the trunks, and SSH and NETCONF access for the CNaaS user. Then run `ztp_switch` with `adopt_existing`. Once both cores are MANAGED, the workflow creates the CNaaS mgmtdomain. Do this before the first config sync: without a mgmtdomain, `core.j2` does not render.
4. **Distribution/access switch**: `create_switch` with role dist or access and the chassis **serial**. The hostname must follow `{site}-{core|dist|access}-{nn}`, for example `campus-dist-01`. If you choose a rack, the next page offers the positions where the switch fits. This creates a planned NetBox device with a management IP, and a PROVISIONING subscription.
5. Cable the new switch and power it on. It DHCP-boots, fetches the bootstrap, and CNaaS marks it **DISCOVERED**.
6. In WFO UI go to **NMS → Discovered** and click **Start ZTP**. The discovered serial is matched to the planned subscription. `ztp_switch` hands the management IP to CNaaS, runs `device_initcheck` (LLDP) and `device_init`, and waits until the switch is MANAGED. If CNaaS uses another IP than NetBox reserved, it stops. Otherwise it writes the status and OS version to NetBox, and the subscription becomes ACTIVE. After a failed init, retry the failed step: it finds the switch again by serial number.
7. **Corelink**: `create_corelink` picks switch A and B and 1 to 8 member port pairs. It creates the aeN LAGs, the members and one cable per member in NetBox, regenerates settings, shows a dry-run diff for confirmation, and then commits on both ends.
8. **Remove a switch**: terminate its corelinks first, then run `terminate_switch`. It removes the switch from CNaaS and the settings and releases its IPs. The NetBox device stays with status `decommissioning`, because the hardware is still in the rack. Delete it in NetBox after you have removed the switch; until then its hostname cannot be used again.

## Ownership rules

- **NetBox** owns devices, serials, racks, IPs, VLANs, LAGs and cables. Never edit CNaaS settings by hand: `services/cnaas_settings.py` overwrites them. A test runs the generated settings through the code of CNaaS-NMS v1.9.0 (`tests/workflows/test_cnaas_settings.py`). It leaves out the management VLAN, because CNaaS-NMS takes that from the mgmtdomain. It stops when two VLANs have the same id, or the same name after special characters are replaced and the name is cut to 32 characters.
- **WFO** owns subscriptions and the workflow history.
- **CNaaS** owns the device state machine, config rendering and pushes, and jobs.

## Management addresses

NetBox decides every management IP. The start of `CAMPUS_MGMT_PREFIX` is fixed:

| Address | Use |
|---|---|
| `.1` | Gateway: VRRP address shared by the core pair |
| `.2` to `.5` | Core switches; the lowest address is the VRRP master |
| From `.6` | Distribution and access switches |

CNaaS does not accept a management IP in a normal init. It does keep the IP of a device that is being replaced. So before every init, `ztp_switch` makes sure CNaaS has an UNMANAGED device with the planned hostname and the IP from NetBox, and then starts the init with `replace_hostname`. The loopback of a core switch is only its `infra_ip` in CNaaS.

**Existing deployments:** the default `CAMPUS_MGMT_VLAN` changed from 10 to 100. Keep `CAMPUS_MGMT_VLAN=10` in `.env` if the campus already uses VLAN 10. Run **Bootstrap campus** again to reserve the fixed addresses; it stops if `.1` is assigned to an interface. Switches that were planned before this change have no management IP: terminate them and run `create_switch` again.

### Upgrade to the names of the technical design

A database migration renames three fields of the Switch block: `switch_name` to `hostname`, `ims_id` to `netbox_device_id` and `mgmt_ipam_id` to `mgmt_ipv4_ipam_id`.

1. Finish or abort running switch and corelink processes. Their saved state still has the old names.
2. Start the new version; the migration runs by itself.
3. Run **Bootstrap campus** again before any other switch workflow. It renames the NetBox role slug `dist` to `distribution` and tags the existing switches with `cnaas-managed`.

Existing switches keep their hostname, also if it does not follow the convention.

## Role mapping

| Campus role (NetBox slug of `dist`: `distribution`) | CNaaS device_type | Template | Corelink config |
|---|---|---|---|
| core | DIST | `core.j2` | `devices/<core>/interfaces.yml`: members get `ifclass: downlink` with an `aggregate_id` |
| dist, access | ACCESS | `access.j2` | Uplinks are detected by LLDP and bundled into `ae0` |

## Known limits / to verify on real hardware

- **`replace_hostname` for new switches** is based on the source code of CNaaS-NMS v1.9.0 and tested against a simulation only. SUNET made it for hardware replacement (spike S4).
- `core.j2` has no default route. If CNaaS or WFO is outside the management VLAN, a config sync cuts them off from the core switches.
- The ACCESS-type uplink LAG and the per-interface `ifclass` names in `access.j2` follow CNaaS's interface types (`ACCESS_UPLINK`, …). Check them against a vJunos or EX lab before production.
- CNaaS init of a DIST device normally expects an EVPN fabric. Adopting the pre-staged core pair (`adopt_existing`) avoids that dependency.
- Steps that write the settings repo or a management address wait for each other (`lock_campus` in `workflows/switch/shared.py`), so several processes can run at the same time. The exception is two corelinks created on the same switch in the same moment: they can choose the same `aeN`. NetBox then refuses the second one, and a retry does not help: abort that process and start again.
- `ztp_switch` and the sync steps block a worker while they wait for CNaaS jobs (default timeout 15 minutes).
- `ztp_switch` is a MODIFY workflow that runs on a PROVISIONING subscription. Start it from NMS → Discovered or the API.
