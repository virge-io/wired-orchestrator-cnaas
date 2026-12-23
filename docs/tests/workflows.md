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

## The settings check with the real CNaaS-NMS code

`test_cnaas_settings.py` clones CNaaS-NMS v1.9.0 and lets its own code read the settings that the workflows generated for a small campus. It needs internet access; `uv` installs Python 3.14 for it. CNaaS-NMS ignores keys it does not know, so the test is stricter and fails on them.

When you upgrade CNaaS-NMS, change the tag and commit at the top of that file as well.
