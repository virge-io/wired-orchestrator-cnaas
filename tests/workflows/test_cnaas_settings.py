"""The settings repo that the workflows generate has to be accepted by CNaaS-NMS itself, not only by our fake."""

import json
import os
import subprocess
from pathlib import Path

import pytest
from sqlalchemy import create_engine, make_url, text

from settings import settings

# The version of the image in docker-compose.campus.yml
CNAAS_TAG, CNAAS_COMMIT = "v1.9.0", "024cd4330ba2d81b1fb35fc93244e6d837be1e48"
CNAAS_REPO = "https://github.com/SUNET/cnaas-nms.git"
SCRIPT = Path(__file__).with_name("cnaas_check_settings.py")


@pytest.fixture
def cnaas_source(tmp_path):
    """The package that pip builds misses the default settings, so run from the source."""
    source = tmp_path / "cnaas-nms"
    subprocess.run(["git", "clone", "-q", "--depth", "1", "-b", CNAAS_TAG, CNAAS_REPO, source], check=True)
    head = subprocess.run(["git", "-C", source, "rev-parse", "HEAD"], check=True, capture_output=True, text=True)
    assert head.stdout.strip() == CNAAS_COMMIT, f"{CNAAS_TAG} was moved to another commit"
    return source


@pytest.fixture
def cnaas_env(db_uri, integration_services):
    """An empty database for CNaaS-NMS next to the one of the orchestrator."""
    url, redis = make_url(db_uri), make_url(integration_services.cache_uri)
    name = f"{url.database}-cnaas"
    engine = create_engine(url.set(database="postgres"), isolation_level="AUTOCOMMIT")
    with engine.connect() as connection:
        connection.execute(text(f'DROP DATABASE IF EXISTS "{name}"'))
        connection.execute(text(f'CREATE DATABASE "{name}"'))
        yield {
            "POSTGRES_DSN": url.set(drivername="postgresql", database=name).render_as_string(hide_password=False),
            "REDIS_HOSTNAME": redis.host,
            "REDIS_PORT": str(redis.port),
        }
        connection.execute(text(f'DROP DATABASE "{name}" WITH (FORCE)'))


def ask_cnaas(source: Path, files: dict[str, str], directory: Path, campus: dict, env: dict) -> dict:
    for name, content in files.items():
        (directory / name).parent.mkdir(parents=True, exist_ok=True)
        (directory / name).write_text(content)
    clean = {k: v for k, v in os.environ.items() if not k.startswith(("UV_", "VIRTUAL_ENV", "PYTHON"))}
    command = ["uv", "run", "--isolated", "--no-project", "--python", "3.14", "--with", source, "python", SCRIPT]
    run = subprocess.run(
        [*command, directory],
        env=clean | env | {"CAMPUS": json.dumps(campus), "PYTHONPATH": str(source / "src")},
        cwd=directory,
        capture_output=True,
        text=True,
    )
    assert run.returncode == 0, f"CNaaS-NMS rejects the settings:\n{run.stdout[-3000:]}\n{run.stderr[-3000:]}"
    return json.loads(run.stdout.splitlines()[-1])


def test_cnaas_accepts_the_generated_settings(campus, corelink, cnaas_source, cnaas_env, tmp_path):
    group = campus.api.ipam.vlan_groups.get(slug=settings.CAMPUS_SITE_SLUG)
    campus.api.ipam.vlans.create(vid=200, name="Staff WiFi", group=group.id)
    campus.adopt("campus-core-02", "SER3")  # also regenerates the settings

    devices = {d["hostname"]: d["device_type"] for d in campus.cnaas.devices.values()}
    facts = {"devices": devices, "vlan": settings.CAMPUS_MGMT_VLAN}
    answer = ask_cnaas(cnaas_source, campus.repo.files(), tmp_path / "repo", facts, cnaas_env)

    assert answer["problems"] == []
    core, dist = answer["devices"]["campus-core-01"], answer["devices"]["campus-dist-01"]
    assert core["interfaces"] == ["xe-0/2/0", "xe-0/2/1"] and dist["interfaces"] == []
    assert {"ALL", "CORE"} <= set(core["groups"]) and {"ALL", "DIST"} <= set(dist["groups"])
    assert core["vlans"] == dist["vlans"] == [200]
    assert core["domain_name"] == dist["domain_name"] == "campus.local"
