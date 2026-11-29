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
