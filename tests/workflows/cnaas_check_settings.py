"""Let the real CNaaS-NMS code judge a generated settings repo: cnaas_check_settings.py <settings directory>.

Runs in its own environment, because CNaaS-NMS needs other versions than the orchestrator (see
test_cnaas_settings.py). It does what ``PUT /repository/settings`` does after the git pull, with the switches of the
test campus in the database. Needs POSTGRES_DSN (an empty database), REDIS_HOSTNAME and REDIS_PORT.
"""

import json
import logging
import os
import sys
from pathlib import Path

os.environ["SETTINGS_LOCAL"] = str(Path(sys.argv[1]).resolve())
os.environ["PERMISSIONS_DISABLED"] = "true"

import pydantic

# CNaaS-NMS silently ignores a key it does not know. Forbid that here, so a wrong key in our generator is noticed.
pydantic.BaseModel.model_config = pydantic.ConfigDict(extra="forbid")

import cnaas_nms.db.base
from cnaas_nms.db import settings
from cnaas_nms.db.device import Device, DeviceState, DeviceType
from cnaas_nms.db.mgmtdomain import Mgmtdomain
from cnaas_nms.db.session import sqla_session
from sqlalchemy import create_engine

# At the top level CNaaS-NMS adds keys of its own, so there only the keys from the settings files are checked
settings.f_root.model_config["extra"] = "ignore"
settings.f_root.model_rebuild(force=True)
check_syntax = settings.check_settings_syntax


def check_syntax_and_keys(found: dict, origin: dict) -> dict:
    if unknown := set(found) - set(settings.f_root.model_fields) - {"groups"}:
        raise settings.SettingsSyntaxError(f"CNaaS-NMS would ignore these keys: {sorted(unknown)}")
    return check_syntax(found, origin)


settings.check_settings_syntax = check_syntax_and_keys


class Problems(logging.Handler):
    """Some problems, such as an incomplete VXLAN, are only logged."""

    def __init__(self) -> None:
        super().__init__(logging.WARNING)
        self.messages: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.messages.append(record.getMessage())


def main() -> None:
    campus = json.loads(os.environ["CAMPUS"])
    cnaas_nms.db.base.Base.metadata.create_all(create_engine(os.environ["POSTGRES_DSN"]))
    problems = Problems()
    settings.get_logger().addHandler(problems)
    with sqla_session() as session:
        devices = [
            Device(hostname=hostname, device_type=DeviceType[device_type], state=DeviceState.MANAGED, platform="junos")
            for hostname, device_type in campus["devices"].items()
        ]
        session.add_all(devices)
        session.flush()
        core = [d.id for d in devices if d.device_type == DeviceType.DIST]
        session.add(Mgmtdomain(device_a_id=core[0], device_b_id=core[1], vlan=campus["vlan"], ipv4_gw="10.100.0.1/24"))
    settings.rebuild_settings_cache()
    result = {}
    with sqla_session() as session:
        for device in session.query(Device).all():
            found, origin = settings.get_settings(device, device.device_type)
            result[device.hostname] = {
                "groups": settings.get_groups(device),
                "vlans": sorted(v["vlan_id"] for v in found["vxlans"].values()),
                "interfaces": [i["name"] for i in found["interfaces"]],
                "domain_name": found["domain_name"],
            }
    print(json.dumps({"devices": result, "problems": problems.messages}))


main()
