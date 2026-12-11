"""Postgres integration fixtures.

These tests need a **real** Postgres. An in-memory stand-in cannot exercise what
they are for: two processes racing a compare-and-set, a transaction rolling back
a partial quota reservation, and column-level GRANTs actually refusing a write.

They skip when `LINKEDIN_PUBLISH_TEST_DSN` is unset. A skip here is a NOT-RUN,
not a pass — the plan's acceptance criterion requires these to have executed
before the durable guarantees may be claimed.

    docker run --rm -e POSTGRES_PASSWORD=pg -p 5432:5432 postgres:16
    export LINKEDIN_PUBLISH_TEST_DSN=postgres://postgres:pg@localhost:5432/postgres
"""

from __future__ import annotations

import os
import sys
from collections.abc import AsyncIterator
from datetime import datetime

import pytest

DSN_ENV = "LINKEDIN_PUBLISH_TEST_DSN"

asyncpg = pytest.importorskip("asyncpg", reason="the `postgres` extra is not installed")


def dsn() -> str:
    """The test DSN, or a skip — except in CI, where a skip is a failure.

    Locally, skipping is the right behaviour: not every machine has a Postgres,
    and the offline tiers still prove plenty. In CI it is the opposite. This tier
    exists because an in-memory store cannot prove multi-process contention or a
    column-level GRANT, so a silent skip there would quietly restore the gap —
    green, and testing nothing. The workflow provides a service container; if the
    DSN is missing, something broke and we want to hear about it.
    """
    value = os.environ.get(DSN_ENV)
    if not value:
        if os.environ.get("CI"):
            pytest.fail(
                f"{DSN_ENV} is unset in CI. This tier must run here — a skip is a "
                "NOT-RUN, not a pass. Check the postgres service container."
            )
        pytest.skip(f"{DSN_ENV} is not set — NOT-RUN, not a pass")
    return value


@pytest.fixture
async def pool(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[object]:
    """A migrated, empty schema, torn down after each test.

    A test marked ``database_clock`` runs on the database's clock (see
    :func:`use_the_database_clock`).
    """
    from linkedin_publish.postgres import apply_migrations

    target = dsn()
    await apply_migrations(target, applied_by="pytest")
    created = await asyncpg.create_pool(target, min_size=1, max_size=8)
    assert created is not None
    try:
        await created.execute(
            "TRUNCATE linkedin_publish.publication_events, linkedin_publish.approvals, "
            "linkedin_publish.commissioning_grants, linkedin_publish.publications, "
            "linkedin_publish.media_uploads, linkedin_publish.request_budgets, "
            "linkedin_publish.account_bindings RESTART IDENTITY CASCADE"
        )
        if request.node.get_closest_marker("database_clock") is not None:
            # Whole seconds, as every fixed instant was: tokens carry epoch seconds.
            use_the_database_clock(await created.fetchval("SELECT date_trunc('second', now())"), monkeypatch)
        yield created
    finally:
        await created.close()


def pytest_configure(config: pytest.Config) -> None:
    config.addinivalue_line(
        "markers", "database_clock: the test's NOW is read from the database it writes to (conftest.py)"
    )


def use_the_database_clock(now: datetime, monkeypatch: pytest.MonkeyPatch) -> None:
    """Put the test's instant on the database's clock, for this test only.

    The schema stamps rows with the server's ``now()`` (``commissioning_grants.issued_at``,
    ``approvals.approved_at``) and checks expiry against it (``import_page_approval``).
    A test that writes a window from a fixed date therefore holds only until that date
    passes: ``NOW = 2026-12-03 10:00`` made ``expires_at = NOW + 1h`` fall before the
    server-stamped ``issued_at`` from 11:00 that day, and every such test went red
    (social-publish run 48749707998). One clock per test: every integration module's
    ``NOW`` (the seeding helpers are shared across modules) and the shared fakes' instants
    are read from the database the rows are written to. A test that never writes a
    server-checked window keeps its fixed instant and stays unmarked.
    """
    from tests import page_fakes, social_fakes

    for name, module in list(sys.modules.items()):
        if name.startswith("tests.integration.") and isinstance(getattr(module, "NOW", None), datetime):
            monkeypatch.setattr(module, "NOW", now)
    monkeypatch.setattr(social_fakes, "NOW", now)
    monkeypatch.setattr(page_fakes, "NOW", now)
    monkeypatch.setattr(page_fakes, "SLOT", now + page_fakes.SLOT_AHEAD)
