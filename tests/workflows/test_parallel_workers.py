"""The worker runs several processes at the same time, so steps that read and then write shared campus state take a lock.

These tests run in one database session, so they check the order (lock first, then read) and not two real workers.
"""

import pytest
from orchestrator.core.db import db
from orchestrator.core.testing import assert_complete, assert_failed, assert_step_name, resume_workflow, run_workflow
from sqlalchemy import event

from services import campus_ipam, cnaas_settings


@pytest.fixture
def order(monkeypatch):
    """The order in which the lock is taken and shared state is used. Cleared when a test starts looking."""
    seen: list[str] = []

    def record(conn, cursor, statement, *args):
        if "pg_advisory_xact_lock" in statement:
            seen.append("lock")

    def spy(module, name):
        original = getattr(module, name)
        monkeypatch.setattr(module, name, lambda *args: (seen.append(name), original(*args))[1])

    spy(cnaas_settings, "render")
    spy(campus_ipam, "allocate_mgmt_ip")
    spy(campus_ipam, "release_mgmt_ip")
    engine = db.engine
    event.listen(engine, "before_cursor_execute", record)
    yield seen
    event.remove(engine, "before_cursor_execute", record)


def test_shared_state_is_only_used_with_the_lock(campus, order):
    order.clear()
    subscription_id = campus.create("campus-core-01", "core", "SER1")
    assert order == ["lock", "allocate_mgmt_ip", "lock", "render"]

    order.clear()
    result, _, _ = run_workflow("terminate_switch", [{"subscription_id": subscription_id}, {}])
    assert_complete(result)
    assert order == ["lock", "release_mgmt_ip", "lock", "render"]

    order.clear()
    result, _, _ = run_workflow("task_regenerate_cnaas_settings", {})
    assert_complete(result)
    assert order == ["lock", "render"]


def test_a_retry_refreshes_cnaas_when_the_commit_already_succeeded(campus):
    campus.cnaas.fail_next["refresh"] = 1
    product_form = campus.create_input("campus-dist-01", "dist", "SER1")
    result, process, log = run_workflow("create_switch", product_form)
    assert_failed(result)
    assert_step_name(log, "Regenerate CNaaS settings from NetBox")

    before = len(campus.cnaas.called("/repository/settings"))
    result, _ = resume_workflow(process, log, {})
    assert_complete(result)
    assert len(campus.cnaas.called("/repository/settings")) == before + 1
