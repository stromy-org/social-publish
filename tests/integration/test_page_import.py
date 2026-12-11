"""The runtime role imports review-page approvals through migration 0010, and only that way.

Connected AS `linkedin_publish_runtime`: it still cannot insert a publication or an
approval directly (AC 13), it can call `import_page_approval`, and the function
refuses any row that is not a pending, text-only, page-shaped import for a matching
Meta binding. One approval imports once, also under concurrency.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from typing import Any

import pytest

from social_publish import ApprovalRefused, import_page_approval, pull_page_approvals
from social_publish.postgres import (
    PostgresPageCursorStore,
    PostgresPageFeed,
    PostgresSocialBindingStore,
    PostgresSocialStore,
)
from tests.integration.conftest import dsn
from tests.page_fakes import INSTANCE, decision, envelope, feed_item, page_record, trust
from tests.social_fakes import NOW, meta_binding

pytestmark = [pytest.mark.integration]

asyncpg = pytest.importorskip("asyncpg")

FB = meta_binding("facebook_page", enabled=(("schedule_post", "text"),))
IG = meta_binding("instagram_professional", enabled=(("publish_post", "text"),))


@pytest.fixture
async def runtime(pool) -> AsyncIterator[Any]:  # noqa: ANN001
    """A pool whose every connection acts with only the runtime role's rights."""
    await PostgresSocialBindingStore(pool).register(FB)
    await PostgresSocialBindingStore(pool).register(IG)

    async def as_runtime(connection: Any) -> None:
        await connection.execute("SET ROLE linkedin_publish_runtime")

    created = await asyncpg.create_pool(dsn(), min_size=1, max_size=6, init=as_runtime)
    try:
        yield created
    finally:
        await created.close()


async def do_import(runtime: Any, dec: Any = None, **kw: Any):  # noqa: ANN201
    # NOW is the database's clock (DATABASE_CLOCK); the database checks expiry against now().
    return await import_page_approval(
        PostgresSocialStore(runtime),
        kw.pop("binding", FB),
        decision=dec or decision(),
        trust=trust(),
        instance=INSTANCE,
        actor="social_publish_meta_job",
        now=NOW,
    )


async def test_the_runtime_role_still_cannot_insert_a_publication_or_an_approval(runtime) -> None:  # noqa: ANN001
    async with runtime.acquire() as connection:
        with pytest.raises(asyncpg.exceptions.InsufficientPrivilegeError):
            await connection.execute(
                "INSERT INTO linkedin_publish.approvals (approval_id, publication_id, payload_digest, binding_id,"
                " approved_by) VALUES ('page_x','pub_x','d',$1,'x')",
                FB.binding_id,
            )
        with pytest.raises(asyncpg.exceptions.InsufficientPrivilegeError):
            await connection.execute(
                "INSERT INTO linkedin_publish.publications (publication_id, subject_kind, subject_id, campaign_id,"
                " post_id, account_id, binding_id, payload_digest, draft, scheduled_at, expires_at)"
                " VALUES ('pub_x','service','fixture-brand','c','p','fb-main',$1,'d','{}',now(),now()+interval '1h')",
                FB.binding_id,
            )


@pytest.mark.database_clock
async def test_the_runtime_role_imports_a_page_approval_once(runtime, pool) -> None:  # noqa: ANN001
    first = await do_import(runtime)
    again = await do_import(runtime)
    assert first.created and not again.created
    assert again.record.publication_id == first.record.publication_id
    assert first.record.state == "pending" and first.record.origin is not None
    assert first.record.origin["kind"] == "facade-page"
    assert await pool.fetchval("SELECT count(*) FROM linkedin_publish.approvals") == 1
    events = await pool.fetch(
        "SELECT kind, actor, detail FROM linkedin_publish.publication_events WHERE publication_id = $1",
        first.record.publication_id,
    )
    assert [(e["kind"], e["actor"]) for e in events] == [("imported", "social_publish_meta_job")]
    assert json.loads(events[0]["detail"])["facade_seq"] == 1


@pytest.mark.database_clock
async def test_concurrent_imports_of_one_page_approval_give_one_owner(runtime, pool) -> None:  # noqa: ANN001
    results = await asyncio.gather(*(do_import(runtime) for _ in range(5)))
    assert len({r.record.publication_id for r in results}) == 1
    assert sum(1 for r in results if r.created) == 1
    assert await pool.fetchval("SELECT count(*) FROM linkedin_publish.publications") == 1


@pytest.mark.database_clock
async def test_a_newer_sequence_supersedes_a_pending_row_and_an_older_one_is_refused(runtime, pool) -> None:  # noqa: ANN001
    first = await do_import(runtime)
    caption = "Fixture news: the season starts Sunday."
    second = await do_import(
        runtime, decision(page_record(envelope(caption=caption), sequence=2), seq=2, caption=caption)
    )
    assert second.created and second.superseded == first.record.publication_id
    assert (
        await pool.fetchval(
            "SELECT state FROM linkedin_publish.publications WHERE publication_id = $1", first.record.publication_id
        )
        == "cancelled"
    )
    older = "Fixture news: an older draft."
    with pytest.raises(ApprovalRefused) as caught:
        await do_import(runtime, decision(page_record(envelope(caption=older)), seq=3, caption=older))
    assert caught.value.code == "superseded"


async def _forge(runtime: Any, mutate: Any) -> str:
    """Call the function as the runtime role with a valid import, mutated; return the refusal."""
    store = PostgresSocialStore(runtime)
    captured: dict[str, Any] = {}

    async def capture(record: Any, approval: Any, **_: Any) -> None:
        captured["record"], captured["approval"] = record, approval

    store.import_page_intent = capture  # type: ignore[method-assign]
    await import_page_approval(
        store, FB, decision=decision(), trust=trust(), instance=INSTANCE, actor="social_publish_meta_job", now=NOW
    )
    record, approval = mutate(captured["record"], captured["approval"])
    real = PostgresSocialStore(runtime)
    with pytest.raises(ApprovalRefused) as caught:
        await real.import_page_intent(record, approval, actor="social_publish_meta_job", at=NOW)
    return caught.value.code


@pytest.mark.parametrize(
    ("label", "mutate", "code"),
    [
        ("scheduled", lambda r, a: (r.model_copy(update={"state": "scheduled"}), a), "not_a_page_import"),
        ("remote id", lambda r, a: (r.model_copy(update={"remote_id": "1_2"}), a), "not_a_page_import"),
        (
            "c3 origin",
            lambda r, a: (r.model_copy(update={"origin": {**r.origin, "kind": "c3-approval"}}), a),
            "not_a_page_import",
        ),
        (
            "media",
            lambda r, a: (r.model_copy(update={"payload": {**r.payload, "media": ["sha256:" + "c" * 64]}}), a),
            "not_a_page_import",
        ),
        (
            "reply",
            lambda r, a: (r.model_copy(update={"payload": {**r.payload, "action": "reply"}}), a),
            "not_a_page_import",
        ),
        (
            "approval id",
            lambda r, a: (r, a.model_copy(update={"approval_id": "page_" + "0" * 32})),
            "not_a_page_import",
        ),
        ("approver", lambda r, a: (r, a.model_copy(update={"approved_by": "fixture-operator"})), "not_a_page_import"),
        (
            "sequence",
            lambda r, a: (r.model_copy(update={"key": r.key.model_copy(update={"post_id": "x.schedule_post.9"})}), a),
            "not_a_page_import",
        ),
        (
            "other binding",
            lambda r, a: (
                r.model_copy(update={"binding_id": IG.binding_id}),
                a.model_copy(update={"binding_id": IG.binding_id}),
            ),
            "binding_mismatch",
        ),
        (
            "native id",
            lambda r, a: (
                r.model_copy(
                    update={
                        "payload": {
                            **r.payload,
                            "account": {**r.payload["account"], "native_account_id": "199999999999999"},
                        }
                    }
                ),
                a,
            ),
            "binding_mismatch",
        ),
    ],
)
async def test_the_page_door_refuses_every_other_shape(runtime, pool, label, mutate, code) -> None:  # noqa: ANN001
    assert await _forge(runtime, mutate) == code, label
    assert await pool.fetchval("SELECT count(*) FROM linkedin_publish.publications") == 0


async def test_the_cursor_moves_forward_only(runtime) -> None:  # noqa: ANN001
    cursors = PostgresPageCursorStore(runtime)
    assert await cursors.get_cursor("fixture", "fixture-brand", FB.binding_id) == 0
    assert await cursors.advance_cursor("fixture", "fixture-brand", FB.binding_id, expected=0, to=4)
    assert not await cursors.advance_cursor("fixture", "fixture-brand", FB.binding_id, expected=0, to=9)
    assert await cursors.get_cursor("fixture", "fixture-brand", FB.binding_id) == 4
    async with runtime.acquire() as connection:
        with pytest.raises(asyncpg.exceptions.InvalidParameterValueError):
            await connection.execute("UPDATE linkedin_publish.page_import_cursors SET after_seq = 1")


@pytest.mark.database_clock
async def test_the_walk_reads_the_feed_function_and_imports_as_the_runtime_role(runtime, pool) -> None:  # noqa: ANN001
    """The facade's function is stubbed here with its contract; its own suite proves its body."""
    decisions = [decision(page_record(envelope(post_id=f"post{i:08d}")), seq=i) for i in (3, 7)]
    page = {"decisions": [feed_item(d) for d in decisions], "next_after": 7}
    await pool.execute(
        "CREATE OR REPLACE FUNCTION public.social_review_publisher_feed(p_scope text, p_instance text, "
        "p_after bigint) RETURNS jsonb LANGUAGE sql STABLE AS "
        f"$$ SELECT CASE WHEN p_after < 7 THEN '{json.dumps(page)}'::jsonb "
        "ELSE jsonb_build_object('decisions', '[]'::jsonb, 'next_after', p_after) END $$"
    )
    await pool.execute(
        "GRANT EXECUTE ON FUNCTION public.social_review_publisher_feed(text, text, bigint) TO linkedin_publish_runtime"
    )
    try:
        report = await pull_page_approvals(
            PostgresSocialStore(runtime),
            PostgresPageCursorStore(runtime),
            PostgresPageFeed(runtime),
            FB,
            scope="fixture",
            trust=trust(),
            instance=INSTANCE,
            actor="social_publish_meta_job",
            now=NOW,
        )
        assert [e["seq"] for e in report.imported] == [3, 7] and report.next_after == 7
        assert await pool.fetchval("SELECT count(*) FROM linkedin_publish.publications") == 2
        again = await pull_page_approvals(
            PostgresSocialStore(runtime),
            PostgresPageCursorStore(runtime),
            PostgresPageFeed(runtime),
            FB,
            scope="fixture",
            trust=trust(),
            instance=INSTANCE,
            actor="social_publish_meta_job",
            now=NOW,
        )
        assert again.imported == [] and again.after_seq == 7
    finally:
        await pool.execute("DROP FUNCTION public.social_review_publisher_feed(text, text, bigint)")
