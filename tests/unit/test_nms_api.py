"""The NMS API while CNaaS-NMS answers, sends an error or is gone."""

from types import SimpleNamespace as NS

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from orchestrator.core.security import authenticate

from services import cnaas_client, netbox, nms_api
from settings import settings


@pytest.fixture
def answer(monkeypatch):
    """What CNaaS-NMS does with a request: a function from request to response."""
    handler = {"answer": None}
    monkeypatch.setattr(settings, "CNAAS_ENABLED", True)
    monkeypatch.setattr(
        cnaas_client,
        "_client",
        lambda: httpx.Client(base_url="https://cnaas", transport=httpx.MockTransport(lambda r: handler["answer"](r))),
    )
    return lambda function: handler.update(answer=function)


@pytest.fixture
def api(monkeypatch):
    switch = NS(hostname="dist-01", role="dist", serial="S1", netbox_device_id=1, model_dump=lambda exclude: {})
    subscription = NS(subscription_id="1", description="dist-01", status="active", switch=switch)
    monkeypatch.setattr(nms_api, "_switch_subscriptions", lambda: [subscription])
    monkeypatch.setattr(nms_api, "subscriptions_by_product_type", lambda *_: [])
    monkeypatch.setattr(netbox, "get_devices", lambda **_: [])
    monkeypatch.setattr(netbox, "get_device", lambda **_: None)
    app = FastAPI()
    app.include_router(nms_api.router)
    app.dependency_overrides[authenticate] = lambda: None
    return TestClient(app)


def bad_gateway(request):
    return httpx.Response(502, text="Bad Gateway")


def refused(request):
    raise httpx.ConnectError("Connection refused")


@pytest.mark.parametrize("failure", [bad_gateway, refused])
def test_unreachable_cnaas_is_not_an_unknown_switch(api, answer, failure):
    answer(failure)
    assert api.get("/nms/switches").json()[0]["cnaas_state"] == "UNREACHABLE"
    assert api.get("/nms/switches/dist-01").json()["cnaas"]["state"] == "UNREACHABLE"


def test_switch_that_cnaas_does_not_know(api, answer):
    answer(lambda _: httpx.Response(200, json={"status": "success", "data": {"devices": []}}))
    assert api.get("/nms/switches").json()[0]["cnaas_state"] is None
    assert api.get("/nms/switches/dist-01").json()["cnaas"] is None


@pytest.mark.parametrize("failure", [bad_gateway, refused])
@pytest.mark.parametrize(
    "method, path",
    [
        ("GET", "/discovered"),
        ("GET", "/jobs"),
        ("POST", "/switches/dist-01/live"),
        ("POST", "/discovered/1/ztp"),
    ],
)
def test_failure_reaches_the_browser_with_a_reason(api, answer, failure, method, path):
    answer(failure)
    response = api.request(method, f"/nms{path}")
    assert response.status_code == 502
    assert response.json()["detail"].startswith("CNaaS-NMS: ")


def test_job_times_have_a_time_zone(api, answer):
    job = {"id": 1, "start_time": "2026-12-23T20:55:41.721374", "finish_time": None}
    answer(lambda _: httpx.Response(200, json={"status": "success", "data": {"jobs": [job]}}))
    row = api.get("/nms/jobs").json()[0]
    assert (row["start_time"], row["finish_time"]) == ("2026-12-23T20:55:41.721374+00:00", None)
