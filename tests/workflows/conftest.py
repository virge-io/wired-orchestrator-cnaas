"""Run whole workflows against a real orchestrator database, with NetBox and CNaaS-NMS replaced by in-memory fakes.

Postgres and Redis come from DATABASE_URI and CACHE_URI, or from temporary containers. See docs/tests/workflows.md.
"""

import os
import subprocess
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace as NS
from typing import Any

import pynetbox
import pytest
from orchestrator.core.db import ProductTable, SubscriptionTable, db, wrapped_db
from orchestrator.core.db.database import SESSION_ARGUMENTS, BaseModel
from orchestrator.core.testing import assert_complete, assert_suspended, resume_workflow, run_workflow
from orchestrator.core.testing.fixtures import (  # noqa: F401
    alembic_config,
    db_uri,
    integration_services,
)
from orchestrator.core.testing.fixtures import database as core_database
from sqlalchemy import make_url, select
from sqlalchemy.orm import scoped_session, sessionmaker

ROOT = Path(__file__).parents[2]
sys.path[:0] = [str(ROOT), str(Path(__file__).parent)]

from cnaas_fake import FakeCnaas  # noqa: E402
from netbox_fake import FakeNetbox  # noqa: E402

import products  # noqa: E402, F401  Side-effects
import workflows  # noqa: E402, F401  Side-effects
from db.models import CustomerTable  # noqa: E402
from products.product_types.switch import Switch  # noqa: E402
from services import cnaas_client, netbox  # noqa: E402
from settings import settings  # noqa: E402

REAL_NETBOX = os.environ.get("NETBOX_TEST_URL")
# In an order in which NetBox allows deletion
WIPE = (
    "dcim.cables dcim.devices ipam.ip_addresses ipam.prefixes ipam.vlans ipam.vlan_groups dcim.racks "
    "extras.config_contexts dcim.sites extras.custom_fields extras.tags dcim.device_roles dcim.device_types "
    "dcim.platforms dcim.manufacturers"
).split()


@pytest.fixture(scope="session", autouse=True)
def only_a_test_database(db_uri: str) -> None:  # noqa: F811
    """The ``database`` fixture drops the database it gets, so never let it be the one of a developer."""
    name = make_url(db_uri).database or ""
    if "test" not in name:
        pytest.exit(
            f"DATABASE_URI points to '{name}'. The tests drop it, so its name must contain 'test'", returncode=2
        )


@pytest.fixture(scope="session")
def database(only_a_test_database: None, request: pytest.FixtureRequest) -> Iterator[None]:
    with contextmanager(core_database.__wrapped__)(
        request.getfixturevalue("db_uri"), request.getfixturevalue("alembic_config")
    ):
        yield


@pytest.fixture(autouse=True)
def db_session(database: None) -> Iterator[None]:
    """Undo everything a test wrote.

    Like the fixture of orchestrator-core, but each session transaction is a savepoint. A failed step rolls its session
    back, and without savepoints that also discards what the earlier steps committed.
    """
    test_db = wrapped_db.wrapped_database
    with test_db.engine.connect() as connection:
        transaction = connection.begin()
        test_db.session_factory = sessionmaker(
            bind=connection, join_transaction_mode="create_savepoint", **SESSION_ARGUMENTS
        )
        test_db.scoped_session = scoped_session(test_db.session_factory, test_db._scopefunc)
        BaseModel.set_query(test_db.scoped_session.query_property())
        yield
        test_db.scoped_session.remove()
        transaction.rollback()


def _endpoint(api: pynetbox.api, name: str) -> Any:
    app, endpoint = name.split(".")
    return getattr(getattr(api, app), endpoint)


@pytest.fixture(scope="session")
def real_netbox() -> pynetbox.api:
    """Only an empty NetBox is accepted: every test wipes it."""
    api = pynetbox.api(REAL_NETBOX, token=os.environ["NETBOX_TEST_TOKEN"])
    if in_use := [name for name in WIPE if _endpoint(api, name).count()]:
        pytest.exit(f"NETBOX_TEST_URL is not empty, refusing to use it. Found: {', '.join(in_use)}", returncode=2)
    return api


@pytest.fixture
def netbox_api(monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest) -> Iterator[Any]:
    """The pynetbox client that the workflows use. ``fake`` is the server behind it, or None for a real NetBox."""
    if REAL_NETBOX:
        api = request.getfixturevalue("real_netbox")
        monkeypatch.setattr(netbox, "api", api)
        yield NS(api=api, fake=None)
        for name in WIPE:
            if rows := list(_endpoint(api, name).all()):
                _endpoint(api, name).delete(rows)
        return
    fake = FakeNetbox()
    api = pynetbox.api("http://netbox:8080", token="test")
    api.http_session.mount("http://", fake)
    monkeypatch.setattr(netbox, "api", api)
    yield NS(api=api, fake=fake)


@pytest.fixture
def cnaas(monkeypatch: pytest.MonkeyPatch) -> FakeCnaas:
    fake = FakeCnaas()
    monkeypatch.setattr(settings, "CNAAS_ENABLED", True)
    monkeypatch.setattr(cnaas_client, "_client", fake.client)
    monkeypatch.setattr(cnaas_client, "time", NS(sleep=lambda seconds: None, monotonic=time.monotonic))
    return fake


class SettingsRepo:
    """The bare git repo that CNaaS reads its settings from."""

    def __init__(self, path: Path) -> None:
        self.path = path

    def _git(self, *args: str) -> str:
        return subprocess.run(["git", "-C", self.path, *args], check=True, capture_output=True, text=True).stdout

    def files(self) -> dict[str, str]:
        names = self._git("ls-tree", "-r", "--name-only", "master").splitlines()
        return {name: self._git("show", f"master:{name}") for name in names}

    def commits(self) -> list[str]:
        return self._git("log", "--format=%s", "master").splitlines()


@pytest.fixture
def settings_repo(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> SettingsRepo:
    bare, seed = tmp_path / "settings.git", tmp_path / "seed"
    identity = ["-c", "user.name=test", "-c", "user.email=test@example.org"]
    for command in (
        ["git", "init", "-q", "--bare", "-b", "master", bare],
        ["git", "init", "-q", "-b", "master", seed],
        ["git", "-C", seed, *identity, "commit", "-q", "--allow-empty", "-m", "seed"],
        ["git", "-C", seed, "push", "-q", bare, "master"],
    ):
        subprocess.run(command, check=True)
    monkeypatch.setattr(settings, "CNAAS_SETTINGS_REPO", str(bare))
    return SettingsRepo(bare)


class Campus:
    """A bootstrapped campus, with shortcuts to bring it into a state from which a test starts."""

    def __init__(self, api: Any, fake: FakeNetbox | None, cnaas: FakeCnaas, repo: SettingsRepo) -> None:
        self.api, self.fake, self.cnaas, self.repo = api, fake, cnaas, repo

    def create_input(self, hostname: str, role: str, serial: str | None, **fields: Any) -> list[dict]:
        product = db.session.scalars(select(ProductTable).where(ProductTable.name == "switch Juniper")).one()
        customer = db.session.scalars(select(CustomerTable)).first()
        form = {
            "customer_id": str(customer.customer_id),
            "role": role,
            "hostname": hostname,
            "type_id": str(self.api.dcim.device_types.get(slug="ex4400-48t").id),
            "serial": serial,
        }
        return [{"product": str(product.product_id)}, {**form, **fields}, {}]

    def create(self, hostname: str, role: str, serial: str | None) -> str:
        """Planned switch. Returns the subscription id."""
        result, _, _ = run_workflow("create_switch", self.create_input(hostname, role, serial))
        assert_complete(result)
        return str(result.unwrap()["subscription_id"])

    def adopt(self, hostname: str, serial: str) -> str:
        """Active core switch."""
        subscription_id = self.create(hostname, "core", serial)
        result, _, _ = run_workflow("ztp_switch", [{"subscription_id": subscription_id}, {"adopt_existing": True}])
        assert_complete(result)
        return subscription_id

    def provision(self, hostname: str, serial: str, role: str = "dist") -> str:
        """Active switch that came up through ZTP."""
        subscription_id = self.create(hostname, role, serial)
        self.cnaas.boot(serial)
        result, _, _ = run_workflow("ztp_switch", [{"subscription_id": subscription_id}, {}])
        assert_complete(result)
        return subscription_id

    def device(self, hostname: str) -> Any:
        return self.api.dcim.devices.get(name=hostname)

    def switch(self, subscription_id: str) -> Any:
        return Switch.from_subscription(subscription_id).switch

    def status(self, subscription_id: str) -> str:
        return db.session.get(SubscriptionTable, subscription_id).status


@pytest.fixture
def campus(netbox_api: Any, cnaas: FakeCnaas, settings_repo: SettingsRepo) -> Campus:
    result, _, _ = run_workflow("task_bootstrap_campus", {})
    assert_complete(result)
    return Campus(netbox_api.api, netbox_api.fake, cnaas, settings_repo)


@pytest.fixture
def switches(campus: Campus):
    return campus.adopt("campus-core-01", "SER1"), campus.provision("campus-dist-01", "SER2")


@pytest.fixture
def corelink(campus, switches):
    """Active corelink with two members."""
    product = db.session.scalars(select(ProductTable).where(ProductTable.name == "corelink")).one()
    customer = db.session.scalars(select(CustomerTable)).first()
    ports = ["xe-0/2/0", "xe-0/2/1"]
    result, process, log = run_workflow(
        "create_corelink",
        [
            {"product": str(product.product_id)},
            {"customer_id": str(customer.customer_id), "side_a": switches[0], "side_b": switches[1]},
            {"a_ports": ports, "b_ports": ports},
            {},
        ],
    )
    assert_suspended(result)
    result, _ = resume_workflow(process, log, {"confirm": True})
    assert_complete(result)
    return str(result.unwrap()["subscription_id"])
