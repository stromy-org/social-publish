"""Review-page approvals imported by the hosted ledger itself (ORG-PLAN-652 C6b).

Records are built exactly as the facade signs them (`tests/page_fakes.py`). Every
refusal must write nothing; one approval imports once per (operation, sequence).
"""

from __future__ import annotations

import copy
from datetime import timedelta
from typing import Any

import pytest

from social_publish import (
    ApprovalRefused,
    InMemorySocialStore,
    PageDecision,
    canonical_digest,
    import_page_approval,
    load_trust,
    page_decisions,
    pull_page_approvals,
)
from social_publish.ledger import check_page_import
from tests.page_fakes import (
    APPROVER,
    CAPTION,
    INSTANCE,
    ISSUER,
    KEY,
    OTHER,
    SLOT,
    FacadeKey,
    FakeFeed,
    MemoryCursors,
    decision,
    envelope,
    issuer_entry,
    page_record,
    trust,
    trust_doc,
)
from tests.social_fakes import NOW, meta_binding

pytestmark = [pytest.mark.contract]

FB = meta_binding("facebook_page", enabled=(("schedule_post", "text"),))
IG = meta_binding("instagram_professional", enabled=(("publish_post", "text"),))


def store() -> InMemorySocialStore:
    return InMemorySocialStore([FB, IG])


async def do_import(st: InMemorySocialStore, dec: PageDecision | None = None, **kw: Any):  # noqa: ANN201
    return await import_page_approval(
        st,
        kw.pop("binding", FB),
        decision=dec or decision(),
        trust=kw.pop("trust_set", None) or trust(),
        instance=kw.pop("instance", INSTANCE),
        actor="social_publish_meta_job",
        now=kw.pop("now", NOW),
    )


async def refused(code: str, dec: PageDecision | None = None, **kw: Any) -> None:
    st = store()
    with pytest.raises(ApprovalRefused) as caught:
        await do_import(st, dec, **kw)
    assert caught.value.code == code, caught.value
    assert await st.all_for_binding(FB.binding_id) == []  # nothing written


# ------------------------------------------------------------------ trust


def test_an_es256_issuer_loads_from_its_public_jwk_only() -> None:
    keys = trust()
    key = keys[KEY.key_id]
    assert key.role == "issuer" and key.alg == "ES256" and key.actor == ISSUER
    assert set(key.principals) == {APPROVER}


@pytest.mark.parametrize(
    ("change", "fragment"),
    [
        ({"public_jwk": {**KEY.jwk(), "d": "secret"}}, "public keys only"),
        ({"role": "operator"}, "role issuer"),
        ({"key_id": "es256:0000000000000000"}, "does not match"),
        ({"principals": [{"actor": "fixture-operator", "grants": []}]}, "not an Entra actor"),
        ({"public_jwk": {**KEY.jwk(), "crv": "P-384"}}, "P-256"),
    ],
)
def test_a_malformed_issuer_entry_is_refused_never_trusted(change: dict[str, Any], fragment: str) -> None:
    with pytest.raises(ApprovalRefused, match=fragment) as caught:
        load_trust(trust_doc(issuer_entry(**change)))
    assert caught.value.code == "trust_invalid"


# ------------------------------------------------------------------ happy path


async def test_a_page_approval_imports_as_one_pending_page_row() -> None:
    st = store()
    outcome = await do_import(st)
    assert outcome.created
    row = outcome.record
    assert row.state == "pending" and row.platform == "facebook_page"
    assert row.intent_id == "fixture-brand/fb-main/0123456789ab/schedule_post"
    assert row.key.post_id == "0123456789ab.schedule_post.1"
    assert row.origin is not None and row.origin["kind"] == "facade-page"
    assert row.origin["facade_seq"] == 1 and row.origin["issuer"] == ISSUER and row.origin["actor"] == APPROVER
    approval = await st.get_approval(row.publication_id)
    assert approval is not None
    assert approval.approval_id == "page_" + canonical_digest(envelope())[:32]
    assert approval.approved_by == f"{APPROVER} via {ISSUER} ({KEY.key_id})"
    # The dispatch window is the C3 one: until ten minutes before the native schedule.
    assert row.expires_at == SLOT - timedelta(minutes=10)


async def test_the_same_page_approval_imported_twice_has_one_owner() -> None:
    st = store()
    first = await do_import(st)
    again = await do_import(st)
    assert first.created and not again.created
    assert again.record.publication_id == first.record.publication_id
    assert len(await st.all_for_binding(FB.binding_id)) == 1


# ------------------------------------------------------------------ origin


async def test_a_tampered_envelope_is_refused() -> None:
    rec = page_record()
    rec["envelope"]["slot_utc"] = (NOW + timedelta(hours=7)).strftime("%Y-%m-%dT%H:%M:%SZ")
    await refused("approval_untrusted", decision(rec))


async def test_a_bad_signature_is_refused() -> None:
    rec = page_record()
    rec["attestation"]["approved_at"] = "2026-12-03T09:59:00Z"  # signed bytes no longer match
    await refused("approval_untrusted", decision(rec))


async def test_a_record_signed_by_an_unlisted_facade_key_is_refused() -> None:
    await refused("approval_untrusted", decision(page_record(key=FacadeKey())))


async def test_an_attestation_that_does_not_name_its_issuer_is_forged() -> None:
    await refused("approval_forged_author", decision(page_record(issuer="another-facade")))


async def test_a_principal_the_trust_does_not_list_is_forged() -> None:
    await refused("approval_forged_author", decision(page_record(actor=OTHER)))


async def test_a_revoked_principal_and_a_revoked_issuer_are_refused() -> None:
    revoked_principal = issuer_entry(
        principals=[
            {
                "actor": APPROVER,
                "revoked_at": "2026-12-01T00:00:00Z",
                "grants": [{"instance_id": "fixture-brand", "accounts": ["fb-main"]}],
            }
        ]
    )
    await refused("grant_revoked", trust_set=trust(revoked_principal))
    await refused("grant_revoked", trust_set=trust(issuer_entry(revoked_at="2026-12-01T00:00:00Z")))


async def test_a_grant_for_another_account_or_instance_is_refused() -> None:
    narrow = issuer_entry(
        principals=[{"actor": APPROVER, "grants": [{"instance_id": "fixture-brand", "accounts": ["ig-main"]}]}]
    )
    await refused("grant_missing", trust_set=trust(narrow))
    elsewhere = issuer_entry(principals=[{"actor": APPROVER, "grants": [{"instance_id": "fixture-other"}]}])
    await refused("grant_missing", trust_set=trust(elsewhere))
    await refused("grant_missing", instance={"instance_id": "fixture-brand", "approvers": []})


async def test_an_approver_or_operator_key_is_not_a_page_record() -> None:
    """A C3 ceremony record verifies, but only an issuer record is a page approval."""
    import base64

    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

    from social_publish import canonical_json
    from social_publish.approval import key_id_for

    seed = Ed25519PrivateKey.from_private_bytes(b"\x01" * 32)
    public = seed.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
    operator = {
        "key_id": key_id_for(public),
        "public_key_b64": base64.b64encode(public).decode(),
        "actor": "fixture-operator",
        "role": "operator",
    }
    rec = page_record()
    rec["attestation"] = {**rec["attestation"], "actor": "fixture-operator", "key_id": operator["key_id"]}
    rec["attestation"].pop("issuer")
    rec["signature_b64"] = base64.b64encode(seed.sign(canonical_json(rec["attestation"]))).decode()
    await refused("approval_untrusted", decision(rec), trust_set=trust(issuer_entry(), operator))


async def test_an_issuer_may_not_sign_a_revocation() -> None:
    await refused("approval_untrusted", decision(page_record(kind="revoke")))


# ------------------------------------------------------------------ digest, grant, window


async def test_caption_bytes_that_do_not_reproduce_the_digest_are_refused() -> None:
    await refused("approval_mismatch", decision(caption=CAPTION + " "))
    await refused("approval_mismatch", decision(caption=None))


async def test_the_facades_revoked_grant_refuses_even_a_valid_signature() -> None:
    await refused("grant_revoked", decision(grant_active=False))


async def test_an_expired_approval_is_refused() -> None:
    await refused("approval_expired", now=NOW + timedelta(hours=6))


async def test_media_and_replies_are_not_page_approvals_in_v1() -> None:
    await refused("media_not_reviewable", decision(page_record(envelope(media=["sha256:" + "c" * 64]))))
    await refused("route_mismatch", decision(page_record(envelope(operation="reply", route="graph_comment_reply"))))


async def test_a_page_approval_for_another_binding_is_refused() -> None:
    await refused(
        "binding_mismatch",
        binding=meta_binding("facebook_page", binding_id="bind-x").model_copy(
            update={"native_account_id": "199999999999999"}
        ),
    )


async def test_a_decline_is_not_an_approval() -> None:
    await refused("not_an_approval", decision(None, outcome="decline"))


# ------------------------------------------------------------------ one owner per (operation, sequence)


async def test_a_newer_sequence_replaces_a_pending_row_and_an_older_one_never_does() -> None:
    st = store()
    first = await do_import(st)
    newer_env = envelope(caption="Fixture news: the season starts Sunday.")
    newer = decision(
        page_record(newer_env, sequence=2, supersedes=canonical_digest(envelope())),
        seq=2,
        caption="Fixture news: the season starts Sunday.",
    )
    second = await do_import(st, newer)
    assert second.created and second.superseded == first.record.publication_id
    old = await st.get(first.record.publication_id)
    assert old is not None and old.state == "cancelled" and old.failure_code == "superseded"
    # Replaying sequence 1 after 2 never takes the operation back.
    stale = decision(
        page_record(envelope(caption="Fixture news: an older draft.")), seq=3, caption="Fixture news: an older draft."
    )
    with pytest.raises(ApprovalRefused) as caught:
        await do_import(st, stale)
    assert caught.value.code == "superseded"


async def test_a_newer_sequence_never_replaces_a_row_that_reached_the_provider() -> None:
    st = store()
    first = await do_import(st)
    await st.compare_and_set(
        first.record.publication_id,
        expected_state="pending",
        expected_attempt_token=None,
        updates={"state": "claimed", "attempt_token": "t"},
    )
    newer_env = envelope(caption="Fixture news: changed.")
    with pytest.raises(ApprovalRefused) as caught:
        await do_import(st, decision(page_record(newer_env, sequence=2), seq=2, caption="Fixture news: changed."))
    assert caught.value.code == "old_action_unresolved"


def test_only_a_pending_text_only_page_shaped_row_passes_the_page_door() -> None:
    """The in-memory twin of migration 0010's shape rules (negative controls)."""
    import asyncio

    st = store()
    outcome = asyncio.run(do_import(st))
    row, approval = outcome.record, asyncio.run(st.get_approval(outcome.record.publication_id))
    assert approval is not None
    check_page_import(row, approval, FB)
    forged: list[tuple[Any, Any]] = [
        (row.model_copy(update={"state": "scheduled"}), approval),
        (row.model_copy(update={"remote_id": "1_2"}), approval),
        (row.model_copy(update={"origin": {**(row.origin or {}), "kind": "c3-approval"}}), approval),
        (row.model_copy(update={"payload": {**row.payload, "media": ["sha256:" + "c" * 64]}}), approval),
        (row, approval.model_copy(update={"approval_id": "page_" + "0" * 32})),
        (row, approval.model_copy(update={"approved_by": "fixture-operator"})),
        (
            row.model_copy(update={"key": row.key.model_copy(update={"post_id": "0123456789ab.schedule_post.9"})}),
            approval,
        ),
    ]
    for bad_row, bad_approval in forged:
        with pytest.raises(ApprovalRefused) as caught:
            check_page_import(bad_row, bad_approval, FB)
        assert caught.value.code == "not_a_page_import"
    with pytest.raises(ApprovalRefused):
        check_page_import(row, approval, IG)


# ------------------------------------------------------------------ the feed walk


def _page_decisions(n: int, *, start: int = 1) -> list[PageDecision]:
    out = []
    for i in range(n):
        env = envelope(post_id=f"post{start + i:08d}")
        out.append(decision(page_record(env), seq=start + i))
    return out


async def pull(st: InMemorySocialStore, feed: FakeFeed, cursors: MemoryCursors, **kw: Any):  # noqa: ANN201
    return await pull_page_approvals(
        st,
        cursors,
        feed,
        kw.pop("binding", FB),
        scope="fixture",
        trust=kw.pop("trust_set", None) or trust(),
        instance=INSTANCE,
        actor="social_publish_meta_job",
        now=NOW,
        **kw,
    )


async def test_the_walk_imports_from_the_cursor_and_moves_it_forward() -> None:
    st, cursors = store(), MemoryCursors()
    tampered = page_record(envelope(post_id="tampered0001"))
    tampered["envelope"]["caption_bytes"] = 1
    decisions = [
        decision(page_record(envelope(post_id="first0000001")), seq=1),
        decision(None, outcome="decline", seq=2),
        decision(
            page_record(
                envelope(
                    post_id="igpost000001",
                    account_id="ig-main",
                    platform="instagram_professional",
                    operation="publish_post",
                    route="graph_api_publish",
                )
            ),
            seq=3,
        ),
        decision(tampered, seq=4),
        decision(page_record(envelope(post_id="second000001")), seq=5),
    ]
    feed = FakeFeed(decisions)
    report = await pull(st, feed, cursors)
    assert [e["seq"] for e in report.imported] == [1, 5]
    assert report.refused == [{"seq": 4, "post_id": "tampered0001", "code": "approval_untrusted"}]
    assert report.skipped == 2  # the decline and the other account's approval
    assert cursors.values[("fixture", "fixture-brand", FB.binding_id)] == 5
    assert len(await st.all_for_binding(FB.binding_id)) == 2
    # The next tick reads after the cursor: nothing is re-imported, nothing re-refused.
    again = await pull(st, feed, cursors)
    assert feed.calls[-1] == 5 and again.imported == [] and again.refused == []


async def test_a_preview_verifies_but_writes_nothing_and_leaves_the_cursor() -> None:
    st, cursors = store(), MemoryCursors()
    report = await pull(st, FakeFeed(_page_decisions(2)), cursors, write=False)
    assert report.preview and [e["seq"] for e in report.imported] == [1, 2]
    assert await st.all_for_binding(FB.binding_id) == [] and cursors.values == {}


async def test_a_full_page_is_followed_by_the_next_one() -> None:
    st, cursors = store(), MemoryCursors()
    feed = FakeFeed(_page_decisions(201))
    report = await pull(st, feed, cursors)
    assert feed.calls == [0, 200] and len(report.imported) == 201 and report.next_after == 201


async def test_a_cursor_another_walk_moved_stops_this_one() -> None:
    st = store()

    class Racing(MemoryCursors):
        async def advance_cursor(self, *a: Any, **k: Any) -> bool:
            return False

    report = await pull(st, FakeFeed(_page_decisions(1)), Racing())
    assert report.stopped == "cursor_moved"


def test_a_malformed_feed_page_is_an_error_not_an_empty_page() -> None:
    for page in (
        {},
        {"decisions": [{"seq": 0}]},
        {"decisions": [{"seq": 2}, {"seq": 1}], "next_after": 2},
        {"decisions": [{"seq": 3}], "next_after": 1},
    ):
        with pytest.raises(ApprovalRefused) as caught:
            page_decisions(copy.deepcopy(page))
        assert caught.value.code == "feed_invalid"
    assert page_decisions({"decisions": [], "next_after": 7}) == ([], 7)
