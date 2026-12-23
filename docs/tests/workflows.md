# Workflow tests

`tests/workflows` runs the campus workflows from the first form to the last step. The orchestrator database is real; NetBox and CNaaS-NMS are in-memory fakes that answer over HTTP, so the real client code runs too. CI runs these tests on every pull request.

```bash
uv sync
uv run pytest tests/workflows
```

This starts temporary Postgres and Redis containers. To use your own, set both `DATABASE_URI` and `CACHE_URI`. The tests **drop** that database, so its name must contain `test`.

| Part | Where | Notes |
|---|---|---|
| Starting points: a bootstrapped campus, a planned or active switch | `conftest.py`, class `Campus` | `campus.create`, `campus.adopt`, `campus.provision` |
| NetBox | `netbox_fake.py` | Fails on an endpoint or filter it does not know. It has no rack elevation |
| CNaaS-NMS | `cnaas_fake.py` | Follows the API of v1.9.0. Inject problems with `fail_next`, `init_compatible`, `override_mgmt_ip`, `diffs` |
| Settings repo | `campus.repo` | A real git repo |

## Against a real NetBox

Do this after a NetBox upgrade, or when you extend `netbox_fake.py`. The tests **wipe** this NetBox after every test and only accept one without data:

```bash
NETBOX_TEST_URL=http://localhost:8000 NETBOX_TEST_TOKEN=nbt_... uv run pytest tests/workflows
```

There is no such option for CNaaS-NMS: a real one also needs switches.
