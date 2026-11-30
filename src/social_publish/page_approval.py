# pyright: reportUnknownMemberType=false, reportUnknownVariableType=false, reportUnknownArgumentType=false
#
# Feed pages and approval records are untrusted JSON, checked field by field; every
# value that leaves this module is validated through `build_import`'s Pydantic models.
"""Import approvals made on the review facade's signed-in page (ORG-PLAN-652 C6b).

The facade (stromy-workflows-mcp) signs a `social-ops-approval-record/1` when a
signed-in approver clicks Approve: an ES256 attestation by a Key Vault key that
never leaves the vault, over the exact envelope the operator's terminal ceremony
would have signed. Until C6b only the operator's terminal turned such a record
into publishing work (`page_review.py import`, then `publish.py`). This module
lets the hosted ledger do it itself, with the same checks:

1. **Origin.** The record verifies against the trust document (`load_trust`):
   the signing key is an `issuer` entry (public JWK only), the attestation names
   that issuer, and the attested actor is one of the principals the entry lists,
   not revoked, with a grant for this instance and account (and listed as an
   approver of the instance). An operator or approver key is not a page record.
2. **Envelope.** The attested digest is the canonical digest of the envelope, the
   attested operation key is the envelope's, and the caption bytes reproduce the
   approved caption digest (`build_import`).
3. **The facade's own grant.** The feed says whether the approver's facade grant
   is still active for that account (`grant_active`). Two grants must agree, as
   in C6: the facade's (revocable at once) and the trust document's (pinned).
4. **Expiry.** A pending row needs an open dispatch window (`approval_expired`).
5. **Single import per (operation_key, sequence).** The publication id is the
   payload digest; the approval id is the envelope digest. The same approval
   imported twice returns its row; a lower or equal sequence never replaces a
   row of its operation (`superseded`); a newer one replaces only a still
   `pending` row (`old_action_unresolved` otherwise).

v1 imports text posts (`schedule_post`, `publish_post`) only, like the page.

**The write path.** The hosted job runs as `linkedin_publish_runtime`, which
holds no INSERT on `publications` or `approvals`. It imports through
`linkedin_publish.import_page_approval` (migration 0010), a SECURITY DEFINER
function that accepts only a pending, text-only, page-origin row whose ids are
derived from its digests, for a Meta binding whose account and native id match,
and that applies the import rule under a lock. It cannot authenticate a record
(PostgreSQL has no ES256), so the signature check above is the job's, against a
trust document from its reviewed configuration.

**The feed.** The facade's store lives in the same database. Its chain v4
function `public.social_review_publisher_feed(scope, instance, after_seq)` is
the only door to it the publisher role holds (no table privilege): at most 200
decisions after the cursor, each approval with its record and caption.
`pull_page_approvals` walks it from a durable per-binding cursor
(`page_import_cursors`): a record that verifies is imported, a definite refusal
is reported once and passed, and a transient failure stops the walk without
moving the cursor past it. In preview mode (`write=False`) nothing is written
and the cursor stays.

This module never touches the network and never holds a private key.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Protocol, runtime_checkable

from .approval import ImportSource, TrustedKey, _operation_key, build_import, verify_record  # pyright: ignore[reportPrivateUsage]
from .canonical import canonical_digest
from .errors import ApprovalRefused, StoreConflict
from .ledger import ImportOutcome, SocialStore
from .model import SocialBinding

__all__ = [
    "FEED_FUNCTION",
    "PAGE_ORIGIN",
    "PAGE_OPERATIONS",
    "PageCursorStore",
    "PageDecision",
    "PageFeed",
    "PagePullReport",
    "import_page_approval",
    "page_decisions",
    "pull_page_approvals",
]

#: The facade's chain v4 function the publisher role may EXECUTE (stromy-workflows-mcp).
FEED_FUNCTION = "public.social_review_publisher_feed"
#: `origin.kind` of a row imported from the review page.
PAGE_ORIGIN = "facade-page"
#: What a v1 page may approve (the facade refuses anything else at publish time).
PAGE_OPERATIONS = frozenset({"schedule_post", "publish_post"})
#: The feed's page size (the facade's LIMIT); a full page means "read again".
FEED_PAGE = 200


@dataclass(frozen=True)
class PageDecision:
    """One decision as the facade's feed returns it."""

    seq: int
    outcome: str
    record: dict[str, Any] | None = None
    caption: str | None = None
    grant_active: bool = False
    post_id: str | None = None


def page_decisions(page: object) -> tuple[list[PageDecision], int]:
    """Parse one feed page: (decisions in seq order, next_after). Malformed is an error."""
    if isinstance(page, str):
        page = json.loads(page)
    if not isinstance(page, dict) or not isinstance(page.get("decisions"), list):
        raise ApprovalRefused("feed_invalid", "the review feed page has no decisions list")
    out: list[PageDecision] = []
    for item in page["decisions"]:
        if not isinstance(item, dict) or not isinstance(item.get("seq"), int) or item["seq"] < 1:
            raise ApprovalRefused("feed_invalid", "a review feed decision has no positive seq")
        record = item.get("record")
        caption = item.get("caption")
        out.append(
            PageDecision(
                seq=int(item["seq"]),
                outcome=str(item.get("outcome")),
                record=record if isinstance(record, dict) else None,
                caption=caption if isinstance(caption, str) else None,
                grant_active=item.get("grant_active") is True,
                post_id=str(item["post_id"]) if item.get("post_id") is not None else None,
            )
        )
    seqs = [d.seq for d in out]
    if seqs != sorted(set(seqs)):
        raise ApprovalRefused("feed_invalid", "review feed decisions are not in strictly increasing seq order")
    next_after = page.get("next_after")
    if not isinstance(next_after, int) or (seqs and next_after < seqs[-1]):
        raise ApprovalRefused("feed_invalid", "the review feed page has no valid next_after")
    return out, next_after


def _target(record: dict[str, Any]) -> tuple[str | None, str | None]:
    envelope = record.get("envelope")
    if not isinstance(envelope, dict):
        return None, None
    target = envelope.get("target")
    account = target.get("account_id") if isinstance(target, dict) else None
    return (str(envelope.get("platform")) if envelope.get("platform") else None), (str(account) if account else None)


async def import_page_approval(
    store: SocialStore,
    binding: SocialBinding,
    *,
    decision: PageDecision,
    trust: dict[str, TrustedKey],
    instance: dict[str, Any],
    actor: str,
    now: datetime | None = None,
) -> ImportOutcome:
    """Verify one facade page decision and import it as a pending row, once.

    Raises `ApprovalRefused` (nothing written) for anything that does not verify.
    """
    moment = (now or datetime.now(UTC)).astimezone(UTC)
    if binding.platform == "linkedin":
        raise ApprovalRefused("binding_mismatch", "page approvals are Meta approvals; this is a LinkedIn binding")
    if decision.outcome != "approve" or decision.record is None:
        raise ApprovalRefused("not_an_approval", f"decision {decision.seq} is a {decision.outcome!r}")
    if decision.caption is None:
        raise ApprovalRefused("approval_mismatch", f"decision {decision.seq} carries no caption")
    record = decision.record
    attestation = verify_record(record, trust, instance, moment)
    key = trust[str(attestation.get("key_id"))]
    if key.role != "issuer":
        raise ApprovalRefused("approval_untrusted", "not a review-page record (its key is not an issuer)")
    envelope: dict[str, Any] = record["envelope"]
    if attestation["kind"] != "approve" or attestation.get("operation_key") != _operation_key(envelope):
        raise ApprovalRefused("approval_untrusted", "the attested operation does not match the envelope")
    if not decision.grant_active:
        raise ApprovalRefused("grant_revoked", "the facade no longer grants this approver the account")
    if envelope.get("operation") not in PAGE_OPERATIONS:
        raise ApprovalRefused("route_mismatch", f"a page approval cannot carry {envelope.get('operation')!r}")
    if envelope.get("media"):
        raise ApprovalRefused("media_not_reviewable", "v1 page approvals are text posts only")
    social, approval = build_import(
        envelope,
        attestation,
        decision.caption,
        binding,
        ImportSource(quiesced=True),
        moment,
        origin={"kind": PAGE_ORIGIN, "issuer": attestation.get("issuer"), "facade_seq": decision.seq},
        approval_id=f"page_{canonical_digest(envelope)[:32]}",
        approved_by=f"{attestation.get('actor')} via {attestation.get('issuer')} ({attestation.get('key_id')})",
    )
    return await store.import_page_intent(social, approval, actor=actor, at=moment)


@runtime_checkable
class PageFeed(Protocol):
    """The facade's decisions after a cursor (`FEED_FUNCTION` semantics)."""

    async def after(self, scope: str, instance_id: str, after_seq: int) -> object: ...


@runtime_checkable
class PageCursorStore(Protocol):
    """A durable cursor per (scope, instance, binding). It only ever moves forward."""

    async def get_cursor(self, scope: str, instance_id: str, binding_id: str) -> int: ...

    async def advance_cursor(
        self, scope: str, instance_id: str, binding_id: str, *, expected: int, to: int
    ) -> bool: ...


@dataclass
class PagePullReport:
    """What one pull did. Ids and codes only: never a caption or a record."""

    after_seq: int
    next_after: int
    imported: list[dict[str, object]] = field(default_factory=list)
    already: list[dict[str, object]] = field(default_factory=list)
    refused: list[dict[str, object]] = field(default_factory=list)
    skipped: int = 0
    stopped: str | None = None
    preview: bool = False

    def summary(self) -> dict[str, object]:
        return {
            "after_seq": self.after_seq,
            "next_after": self.next_after,
            "imported": self.imported,
            "already_imported": self.already,
            "refused": self.refused,
            "skipped": self.skipped,
            "stopped": self.stopped,
            "preview": self.preview,
        }


#: Refusals a retry cannot change: the cursor passes them (they are reported once).
_TRANSIENT = frozenset({"verifier_unavailable"})


async def pull_page_approvals(
    store: SocialStore,
    cursors: PageCursorStore,
    feed: PageFeed,
    binding: SocialBinding,
    *,
    scope: str,
    trust: dict[str, TrustedKey],
    instance: dict[str, Any],
    actor: str,
    now: datetime | None = None,
    write: bool = True,
    max_pages: int = 5,
) -> PagePullReport:
    """Walk the facade's feed from this binding's cursor and import what verifies.

    Only approvals for this binding's platform and account are this job's work;
    declines and other accounts are passed (`skipped`). With `write=False` the
    walk verifies and reports but imports nothing and leaves the cursor.
    """
    moment = (now or datetime.now(UTC)).astimezone(UTC)
    instance_id = str(instance.get("instance_id"))
    start = await cursors.get_cursor(scope, instance_id, binding.binding_id)
    report = PagePullReport(after_seq=start, next_after=start, preview=not write)
    position = start
    for _ in range(max(1, max_pages)):
        decisions, next_after = page_decisions(await feed.after(scope, instance_id, position))
        passed = position
        for decision in decisions:
            platform, account = _target(decision.record or {})
            if decision.outcome != "approve" or platform != binding.platform or account != binding.account_id:
                report.skipped += 1
                passed = decision.seq
                continue
            entry: dict[str, object] = {"seq": decision.seq, "post_id": decision.post_id}
            try:
                if not write:
                    await _preview(decision, binding, trust, instance, moment)
                    report.imported.append(entry)
                    passed = decision.seq
                    continue
                outcome = await import_page_approval(
                    store, binding, decision=decision, trust=trust, instance=instance, actor=actor, now=moment
                )
            except ApprovalRefused as exc:
                if exc.code in _TRANSIENT:
                    report.stopped = exc.code
                    break
                report.refused.append({**entry, "code": exc.code})
                passed = decision.seq
                continue
            except StoreConflict as exc:
                report.stopped = f"store_conflict: {exc}"[:200]
                break
            entry["publication_id"] = outcome.record.publication_id
            (report.imported if outcome.created else report.already).append(entry)
            passed = decision.seq
        else:
            # The whole page was handled: the cursor may pass declines and gaps too.
            passed = max(passed, next_after)
        if write and passed > position:
            if not await cursors.advance_cursor(scope, instance_id, binding.binding_id, expected=position, to=passed):
                report.stopped = "cursor_moved"  # another replica advanced it; its walk owns the rest
                break
        position = passed
        report.next_after = position
        if report.stopped or len(decisions) < FEED_PAGE:
            break
    return report


async def _preview(
    decision: PageDecision,
    binding: SocialBinding,
    trust: dict[str, TrustedKey],
    instance: dict[str, Any],
    moment: datetime,
) -> None:
    """Every check of `import_page_approval`, against a store that writes nothing."""

    class _NoWrite:
        async def import_page_intent(self, *_a: object, **_k: object) -> None:
            return None

    await import_page_approval(
        _NoWrite(),  # type: ignore[arg-type]
        binding,
        decision=decision,
        trust=trust,
        instance=instance,
        actor="preview",
        now=moment,
    )
