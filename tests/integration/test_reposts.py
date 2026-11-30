"""One destination/content owner under concurrent approvals and a separate writer-only repost decision."""

import asyncio
import json
from datetime import UTC, datetime, timedelta

import asyncpg
import pytest
from click.testing import CliRunner

from linkedin_publish.cli import main
from tests.integration.conftest import dsn
from tests.integration.test_social_migration import META_BINDING_SQL, PUB_SQL, _linkedin_binding

pytestmark = pytest.mark.integration

APPROVE = """INSERT INTO linkedin_publish.approvals (approval_id,publication_id,payload_digest,binding_id,approved_by)
             VALUES ($1,$1,'d',$2,'reviewer')"""
CONFIRM = "SELECT linkedin_publish.confirm_repost($1,$2,$3,$4,$5)"


@pytest.mark.parametrize("platform", ["linkedin", "facebook_page", "instagram_professional"])
async def test_distinct_approvals_need_one_additional_confirmation(pool, platform):
    now = datetime.now(UTC)
    if platform == "linkedin":
        await _linkedin_binding(pool)
        binding = "bind-li"
        draft = {"author_urn": "urn:li:person:x", "commentary": "A fixture update", "visibility": "PUBLIC"}
    else:
        binding = "bind-meta"
        await pool.execute(META_BINDING_SQL, binding, None, "meta_graph", platform, "12345")
        draft = {"format": "feed_image", "caption": "A fixture update", "media": ["sha256:" + "1" * 64]}

    for name in ("slot-a", "slot-b"):
        await pool.execute(PUB_SQL, name, binding, "pending", now, now + timedelta(hours=1), platform, None, None)
        content = draft if platform == "linkedin" else {**draft, "slot_utc": name, "envelope_sha256": name}
        await pool.execute(
            "UPDATE linkedin_publish.publications SET draft=$2::jsonb WHERE publication_id=$1",
            name,
            json.dumps(content),
        )
    await asyncio.gather(*(pool.execute(APPROVE, name, binding) for name in ("slot-a", "slot-b")))
    holds = await pool.fetch("SELECT publication_id, original_id FROM linkedin_publish.repost_holds")
    assert len(holds) == 1
    copy, original = holds[0]
    assert {copy, original} == {"slot-a", "slot-b"}
    claim = "UPDATE linkedin_publish.publications SET state='claimed' WHERE publication_id=$1 AND state='pending'"
    assert await pool.execute(claim, copy) == "UPDATE 0"
    assert await pool.execute(claim, original) == "UPDATE 1"
    runner = CliRunner()
    options = ["--binding", binding, "--dsn", dsn()]
    listed = await asyncio.to_thread(runner.invoke, main, ["approval", "reposts", *options])
    assert listed.exit_code == 0, listed.exception
    assert json.loads(listed.output)[0]["publication_id"] == copy
    decision = [
        "approval",
        "confirm-repost",
        *options,
        "--publication",
        copy,
        "--original",
        original,
        "--digest",
        "d",
        "--actor",
        "reviewer",
    ]
    declined = await asyncio.to_thread(runner.invoke, main, decision, input="n\n")
    assert declined.exit_code != 0
    async with pool.acquire() as conn:
        with pytest.raises(asyncpg.InsufficientPrivilegeError):
            async with conn.transaction():
                await conn.execute("SET LOCAL ROLE linkedin_publish_runtime")
                await conn.fetchval(CONFIRM, copy, binding, "d", original, "reviewer")
        async with conn.transaction():
            await conn.execute("SET LOCAL ROLE linkedin_publish_writer")
            assert not await conn.fetchval(CONFIRM, copy, binding, "stale", original, "reviewer")
            assert not await conn.fetchval(CONFIRM, copy, binding, "d", "wrong-original", "reviewer")
    accepted = await asyncio.to_thread(runner.invoke, main, decision, input="y\n")
    assert accepted.exit_code == 0, accepted.exception
    assert not await pool.fetchval(CONFIRM, copy, binding, "d", original, "reviewer")
    assert await pool.execute(claim, copy) == "UPDATE 1"


async def test_fingerprint_separates_destinations_and_exact_content(pool):
    key = "SELECT linkedin_publish.repost_key($1,$2,$3::jsonb)"
    payload = {"caption": "Hello", "media": ["a", "b"]}

    async def digest(platform="facebook_page", dest="123", **changes):
        return await pool.fetchval(key, platform, dest, json.dumps({**payload, **changes}))

    base = await digest()
    assert await digest(slot_utc="later", envelope_sha256="new approval") == base
    assert await digest(platform="instagram_professional") != base
    assert await digest(dest="456") != base
    assert await digest(media=["b", "a"]) != base
    assert await digest(caption="Hello!") != base

    async def image_key(filename, sha):
        image = {"kind": "image", "asset": {"sha256": sha, "filename": filename}}
        draft = {"commentary": "Hello", "media": image}
        return await pool.fetchval(key, "linkedin", "urn:li:person:x", json.dumps(draft))

    assert await image_key("one.png", "a" * 64) == await image_key("renamed.png", "a" * 64)
    assert await image_key("one.png", "a" * 64) != await image_key("one.png", "b" * 64)


# ------------------------------------------------- never-sent originals (0012)
#
# Live, 2026-11-30: an approval that expired `pending` with no remote id held its
# re-approval as a "repost". A copy that never reached the platform is not an
# original; one that is, or may be, live still is.

NEVER_SENT = "0012_repost_never_sent_original"
FB_PAGE = "100000000000001"
DRAFT = {"format": "text", "caption": "A fixture update", "action": "schedule_post"}
HOLDS = "SELECT publication_id, original_id, confirmed_by FROM linkedin_publish.repost_holds ORDER BY 1"
OWNER = "SELECT publication_id FROM linkedin_publish.post_content_owners"


async def _fb_copy(db, name: str, *, caption: str = DRAFT["caption"]) -> None:  # noqa: ANN001
    start = datetime.now(UTC)
    await db.execute(
        PUB_SQL, name, "bind-fb", "pending", start, start + timedelta(hours=1), "facebook_page", None, None
    )
    content = {**DRAFT, "caption": caption, "slot_utc": name, "envelope_sha256": name}
    await db.execute(
        "UPDATE linkedin_publish.publications SET draft=$2::jsonb WHERE publication_id=$1", name, json.dumps(content)
    )
    await db.execute(APPROVE, name, "bind-fb")


async def _close(db, name: str, state: str, remote_id: str | None = None) -> None:  # noqa: ANN001
    if state == "lapsed":  # still `pending`, but its window has passed: it can never be sent
        await db.execute(
            "UPDATE linkedin_publish.publications SET scheduled_at = now() - interval '2 hours', "
            "expires_at = now() - interval '1 hour' WHERE publication_id = $1",
            name,
        )
        return
    await db.execute(
        "UPDATE linkedin_publish.publications SET state=$2, remote_id=$3 WHERE publication_id=$1",
        name,
        state,
        remote_id,
    )


@pytest.mark.parametrize("state", ["expired", "failed", "cancelled", "lapsed"])
async def test_a_never_sent_original_does_not_hold_its_copy(pool, state):
    await pool.execute(META_BINDING_SQL, "bind-fb", None, "meta_graph", "facebook_page", FB_PAGE)
    await _fb_copy(pool, "first")
    await _close(pool, "first", state)

    await _fb_copy(pool, "again")

    assert await pool.fetch(HOLDS) == []
    assert await pool.fetchval(OWNER) == "again"
    row = await pool.fetchrow(
        "SELECT not_before, failure_code FROM linkedin_publish.publications WHERE publication_id='again'"
    )
    assert row["not_before"] is None and row["failure_code"] is None


@pytest.mark.parametrize(
    ("state", "remote_id"),
    [
        ("sending", None),
        ("unknown", None),
        ("scheduled", f"{FB_PAGE}_1"),
        ("published", f"{FB_PAGE}_1"),
        ("removed", f"{FB_PAGE}_1"),
        ("cancelled", f"{FB_PAGE}_1"),  # a withdrawn remote schedule reached the platform
        ("failed", f"{FB_PAGE}_1"),
        ("pending", None),  # approved and still inside its window: it may yet be sent
    ],
)
async def test_an_original_that_is_or_may_be_live_still_holds(pool, state, remote_id):
    await pool.execute(META_BINDING_SQL, "bind-fb", None, "meta_graph", "facebook_page", FB_PAGE)
    await _fb_copy(pool, "first")
    if state != "pending":
        await _close(pool, "first", state, remote_id)

    await _fb_copy(pool, "again")

    assert [tuple(r) for r in await pool.fetch(HOLDS)] == [("again", "first", None)]
    claim = "UPDATE linkedin_publish.publications SET state='claimed' WHERE publication_id='again' AND state='pending'"
    assert await pool.execute(claim) == "UPDATE 0"


async def test_a_held_copy_is_released_when_its_original_closes_unsent(pool):
    await pool.execute(META_BINDING_SQL, "bind-fb", None, "meta_graph", "facebook_page", FB_PAGE)
    for name in ("first", "second", "third"):
        await _fb_copy(pool, name)
    assert [tuple(r)[:2] for r in await pool.fetch(HOLDS)] == [("second", "first"), ("third", "first")]

    await _close(pool, "first", "expired")

    holds = [tuple(r) for r in await pool.fetch(HOLDS)]
    # The oldest copy takes the key and is released; the next one stays held against it.
    assert holds == [("second", "first", "ledger:original_never_sent"), ("third", "second", None)]
    assert await pool.fetchval(OWNER) == "second"
    row = await pool.fetchrow(
        "SELECT not_before, failure_code FROM linkedin_publish.publications WHERE publication_id='second'"
    )
    assert row["not_before"] is None and row["failure_code"] is None
    kinds = await pool.fetch(
        "SELECT publication_id, kind, detail FROM linkedin_publish.publication_events "
        "WHERE detail ? 'reason' OR detail ? 'previous_original_id' "
        "ORDER BY event_id"
    )
    assert [(r["publication_id"], r["kind"]) for r in kinds] == [
        ("second", "repost_released"),
        ("third", "repost_held"),
    ]
    claim = "UPDATE linkedin_publish.publications SET state='claimed' WHERE publication_id=$1 AND state='pending'"
    assert await pool.execute(claim, "second") == "UPDATE 1"
    assert await pool.execute(claim, "third") == "UPDATE 0"


async def test_a_live_copy_wins_the_key_over_a_never_sent_owner(pool):
    """A confirmed repost went out while the first copy expired: the next copy is held against the live one."""
    await pool.execute(META_BINDING_SQL, "bind-fb", None, "meta_graph", "facebook_page", FB_PAGE)
    await _fb_copy(pool, "first")
    await _fb_copy(pool, "confirmed")
    async with pool.acquire() as conn, conn.transaction():
        await conn.execute("SET LOCAL ROLE linkedin_publish_writer")
        assert await conn.fetchval(CONFIRM, "confirmed", "bind-fb", "d", "first", "reviewer")
    await _close(pool, "confirmed", "published", f"{FB_PAGE}_7")
    await _close(pool, "first", "expired")

    await _fb_copy(pool, "third")

    assert await pool.fetchval(OWNER) == "confirmed"
    held = await pool.fetchrow(
        "SELECT original_id, confirmed_at FROM linkedin_publish.repost_holds WHERE publication_id='third'"
    )
    assert held["original_id"] == "confirmed" and held["confirmed_at"] is None


async def test_0012_releases_holds_already_stuck_on_a_never_sent_original(pool, monkeypatch):
    """The live shape under 0011: a lapsed pending original holds its re-approval; 0012 frees it, once."""
    from linkedin_publish import postgres as pg
    from tests.integration.test_social_migration import scratch

    async with scratch(pool, monkeypatch, upto="0011_interactive_drafts") as (target, db):
        await db.execute(META_BINDING_SQL, "bind-fb", None, "meta_graph", "facebook_page", FB_PAGE)
        await _fb_copy(db, "lapsed")
        await _close(db, "lapsed", "lapsed")
        await _fb_copy(db, "reapproved")  # 0009: held against a copy that never reached the platform
        other = "Another fixture update"
        await _fb_copy(db, "live", caption=other)
        await _close(db, "live", "published", f"{FB_PAGE}_9")
        await _fb_copy(db, "live-again", caption=other)  # a real repost of a live post: must stay held
        before = [tuple(r)[:2] for r in await db.fetch(HOLDS)]
        assert before == [("live-again", "live"), ("reapproved", "lapsed")]

        assert await pg.apply_migrations(target, applied_by="pytest") == [NEVER_SENT]

        holds = [tuple(r) for r in await db.fetch(HOLDS)]
        assert holds == [("live-again", "live", None), ("reapproved", "lapsed", "ledger:original_never_sent")]
        row = await db.fetchrow(
            "SELECT not_before, failure_code FROM linkedin_publish.publications WHERE publication_id='reapproved'"
        )
        assert row["not_before"] is None and row["failure_code"] is None
        assert await pg.apply_migrations(target, applied_by="pytest") == []
        sql = next(p for p in pg.migration_files() if p.stem == NEVER_SENT).read_text()
        async with db.acquire() as conn, conn.transaction():  # the file body re-runs harmlessly
            await conn.execute(sql)
        assert [tuple(r) for r in await db.fetch(HOLDS)] == holds
        for role in ("linkedin_publish_runtime", "linkedin_publish_writer"):
            async with db.acquire() as conn:
                await conn.execute(f"SET ROLE {role}")
                await pg.check_compatible(conn)
                await conn.execute("RESET ROLE")
