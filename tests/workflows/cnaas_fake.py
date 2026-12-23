"""In-memory CNaaS-NMS at the HTTP level, following the API of v1.9.0 as read from its source.

Jobs run SCHEDULED -> RUNNING -> FINISHED, one state per poll. Every call is recorded in ``calls``, so a test can
check what the orchestrator asked for and in which order. Unknown calls fail the test.
"""

import json
import re
from collections import Counter
from typing import Any

import httpx


class FakeCnaas:
    def __init__(self) -> None:
        self.devices: dict[int, dict] = {}
        self.mgmtdomains: list[dict] = []
        self.jobs: dict[int, dict] = {}
        self.calls: list[tuple[str, str, dict]] = []
        self.diffs: dict[str, str] = {}  # hostname -> what the next sync would change
        self.lldp: dict[str, dict] = {}
        self.init_compatible = True
        self.fail_next: Counter[str] = Counter()  # job type or "refresh" -> number of failures
        self.override_mgmt_ip: str | None = None  # an address CNaaS picks instead of the planned one
        self.down = False
        self.last_id = 0

    # --- test helpers -------------------------------------------------------------------------------

    def boot(self, serial: str) -> int:
        """A factory-default switch came up through ZTP."""
        return self._add(hostname=f"mac-{serial.lower()}", serial=serial, state="DISCOVERED", device_type="UNKNOWN")

    def device(self, hostname: str) -> dict:
        return next(d for d in self.devices.values() if d["hostname"] == hostname)

    def called(self, path: str) -> list[dict]:
        return [body for _, called, body in self.calls if called == path]

    def client(self) -> httpx.Client:
        return httpx.Client(base_url="https://cnaas/api/v1.0", transport=httpx.MockTransport(self._send))

    # --- HTTP ---------------------------------------------------------------------------------------

    def _send(self, request: httpx.Request) -> httpx.Response:
        if self.down:
            return httpx.Response(502, text="Bad Gateway")
        path = request.url.path.removeprefix("/api/v1.0")
        body = json.loads(request.content) if request.content else {}
        if request.method != "GET":
            self.calls.append((request.method, path, body))
        name, _, argument = path.strip("/").partition("/")
        handler = getattr(self, f"_{request.method.lower()}_{name}", None)
        assert handler, f"FakeCnaas does not know {request.method} {path}"
        status, data, extra = handler(argument, body, dict(request.url.params))
        ok = "success" if status < 400 else "error"
        return httpx.Response(status, json={"status": ok, "data": data, **extra})

    def _add(self, **fields: Any) -> int:
        self.last_id += 1
        defaults = {"management_ip": None, "infra_ip": None, "serial": None, "os_version": None, "platform": "junos"}
        self.devices[self.last_id] = {**defaults, **fields, "id": self.last_id, "synchronized": False}
        return self.last_id

    def _job(self, function: str, result: dict | None = None, effect: Any = None) -> tuple[int, Any, dict]:
        self.last_id += 1
        failed = self.fail_next[function] > 0
        self.fail_next[function] -= failed
        self.jobs[self.last_id] = {
            "id": self.last_id,
            "function_name": function,
            "status": "SCHEDULED",
            "result": result or {},
            "exception": {"message": "injected failure"} if failed else None,
            "effect": None if failed else effect,
        }
        return 200, "Scheduled job", {"job_id": self.last_id}

    def _get_job(self, argument: str, body: dict, params: dict) -> tuple[int, Any, dict]:
        job = self.jobs[int(argument)]
        if job["status"] == "SCHEDULED":
            job["status"] = "RUNNING"
        elif job["status"] == "RUNNING":
            job["status"] = "EXCEPTION" if job["exception"] else "FINISHED"
            if job["effect"]:
                job["effect"]()
        return 200, {"jobs": [{k: v for k, v in job.items() if k != "effect"}]}, {}

    # --- devices --------------------------------------------------------------------------------------

    def _get_devices(self, argument: str, body: dict, params: dict) -> tuple[int, Any, dict]:
        filters = {m[1]: v for k, v in params.items() if (m := re.fullmatch(r"filter\[(\w+)\]", k))}
        found = [d for d in self.devices.values() if all(d[k] == v for k, v in filters.items())]
        return 200, {"devices": found}, {}

    def _get_device(self, argument: str, body: dict, params: dict) -> tuple[int, Any, dict]:
        name, _, detail = argument.partition("/")
        if detail == "lldp_neighbors":
            return 200, {"lldp_neighbors": self.lldp.get(name, {})}, {}
        assert not detail, f"FakeCnaas does not know device/{argument}"
        found = [d for d in self.devices.values() if name in (d["hostname"], str(d["id"]))]
        return (200, {"devices": found}, {}) if found else (404, "Device not found", {})

    def _post_device(self, argument: str, body: dict, params: dict) -> tuple[int, Any, dict]:
        if any(d["hostname"] == body["hostname"] for d in self.devices.values()):
            return 400, "Hostname is already in use", {}
        device_id = self._add(**body)
        return 200, {"added_device": self.devices[device_id]}, {}

    def _put_device(self, argument: str, body: dict, params: dict) -> tuple[int, Any, dict]:
        self.devices[int(argument)].update(body)
        return 200, {"updated_device": self.devices[int(argument)]}, {}

    def _delete_device(self, argument: str, body: dict, params: dict) -> tuple[int, Any, dict]:
        device_id = int(argument)
        if body.get("factory_default"):
            if self.devices[device_id]["state"] != "MANAGED":
                return 400, "Only a MANAGED device can be reset to factory default", {}
            return self._job("factory_default", effect=lambda: self.devices.pop(device_id))
        return 200, {"deleted_device": self.devices.pop(device_id)}, {}

    # --- init ---------------------------------------------------------------------------------------------

    def _post_device_initcheck(self, argument: str, body: dict, params: dict) -> tuple[int, Any, dict]:
        return 200, {"compatible": self.init_compatible, "linknets": [], "neighbors": []}, {}

    def _post_device_init(self, argument: str, body: dict, params: dict) -> tuple[int, Any, dict]:
        """With replace_hostname the UNMANAGED device continues with its own id and address, and gets the serial."""
        assert body["replace_hostname"] is True
        discovered = self.devices[int(argument)]
        replaced = next((d for d in self.devices.values() if d["hostname"] == body["hostname"]), None)
        if discovered["state"] != "DISCOVERED" or replaced is None or replaced["state"] != "UNMANAGED":
            return 400, "Device can not be initialised", {}

        def effect() -> None:
            del self.devices[discovered["id"]]
            replaced.update(serial=discovered["serial"], state="MANAGED", os_version="23.4R2")
            replaced["management_ip"] = self.override_mgmt_ip or replaced["management_ip"]

        failing = self.fail_next["device_init"] > 0
        response = self._job("device_init", effect=effect)
        if failing:  # a failed init uses up the prepared device, and the switch is discovered again
            del self.devices[replaced["id"]], self.devices[discovered["id"]]
            self.boot(discovered["serial"])
        return response

    def _post_device_update_facts(self, argument: str, body: dict, params: dict) -> tuple[int, Any, dict]:
        return self._job("update_facts", effect=lambda: self.device(body["hostname"]).update(os_version="23.4R2"))

    def _post_device_update_interfaces(self, argument: str, body: dict, params: dict) -> tuple[int, Any, dict]:
        return self._job("update_interfaces")

    def _post_device_syncto(self, argument: str, body: dict, params: dict) -> tuple[int, Any, dict]:
        hostname = body["hostname"]
        result = {"devices": {hostname: {"job_tasks": [{"diff": self.diffs.get(hostname, "")}]}}}

        def effect() -> None:
            if not body["dry_run"]:
                self.diffs.pop(hostname, None)
                self.device(hostname)["synchronized"] = True

        return self._job("sync_devices", result, effect)

    # --- management domains and repositories ----------------------------------------------------------------

    def _get_mgmtdomains(self, argument: str, body: dict, params: dict) -> tuple[int, Any, dict]:
        return 200, {"mgmtdomains": self.mgmtdomains}, {}

    def _post_mgmtdomains(self, argument: str, body: dict, params: dict) -> tuple[int, Any, dict]:
        self.last_id += 1
        self.mgmtdomains.append({**body, "id": self.last_id})
        return 200, {"added_mgmtdomain": self.mgmtdomains[-1]}, {}

    def _put_repository(self, argument: str, body: dict, params: dict) -> tuple[int, Any, dict]:
        assert (argument, body) == ("settings", {"action": "refresh"})
        if self.fail_next["refresh"] > 0:
            self.fail_next["refresh"] -= 1
            return 500, "injected failure", {}
        return 200, "Commit fake master by wfo", {}
