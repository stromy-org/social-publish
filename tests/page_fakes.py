"""Review-page approval records as the facade signs them, with a test-only ES256 key.

The shapes are the facade's (stromy-workflows-mcp `social_review.attestation` and
`sign_record`): an ES256 signature, raw r || s as Key Vault returns it, over the
canonical attestation, with `issuer`, `presence` and the page evidence. The key is
generated per process and never signs a real approval. Fixtures only:
`fixture-brand`, an `entra:` principal made of zero UUIDs.
"""

from __future__ import annotations

import base64
import copy
import hashlib
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature

from social_publish import PageDecision, canonical_digest, canonical_json, es256_key_id, load_trust
from tests.social_fakes import NOW, PAGE

ISSUER = "stromy-workflows-facade"
APPROVER = "entra:00000000-0000-0000-0000-00000000000a:00000000-0000-0000-0000-0000000000b1"
OTHER = "entra:00000000-0000-0000-0000-00000000000a:00000000-0000-0000-0000-0000000000c2"
INSTANCE: dict[str, Any] = {
    "instance_id": "fixture-brand",
    "approvers": [{"name": APPROVER}],
}
CAPTION = "Fixture news: the season starts Saturday."
#: How far ahead of the clock the default slot sits. Defaults are read at call time, so a
#: test that moves `NOW`/`SLOT` (the integration tier, onto the database clock) moves them.
SLOT_AHEAD = timedelta(hours=6)
SLOT = NOW + SLOT_AHEAD


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


@dataclass
class FacadeKey:
    """A facade signer stand-in: P-256, raw r || s signatures."""

    private: ec.EllipticCurvePrivateKey = field(default_factory=lambda: ec.generate_private_key(ec.SECP256R1()))

    @property
    def point(self) -> bytes:
        numbers = self.private.public_key().public_numbers()
        return b"\x04" + numbers.x.to_bytes(32, "big") + numbers.y.to_bytes(32, "big")

    @property
    def key_id(self) -> str:
        return es256_key_id(self.point)

    def jwk(self) -> dict[str, str]:
        return {"kty": "EC", "crv": "P-256", "x": _b64url(self.point[1:33]), "y": _b64url(self.point[33:])}

    def sign(self, message: bytes) -> bytes:
        r, s = decode_dss_signature(self.private.sign(message, ec.ECDSA(hashes.SHA256())))
        return r.to_bytes(32, "big") + s.to_bytes(32, "big")


KEY = FacadeKey()


def issuer_entry(key: FacadeKey = KEY, **overrides: Any) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "alg": "ES256",
        "key_id": key.key_id,
        "public_jwk": key.jwk(),
        "actor": ISSUER,
        "role": "issuer",
        "principals": [
            {"actor": APPROVER, "grants": [{"instance_id": "fixture-brand", "accounts": ["fb-main", "ig-main"]}]}
        ],
    }
    entry.update(overrides)
    return entry


def trust_doc(*entries: dict[str, Any]) -> dict[str, Any]:
    return {"schema_version": "social-ops-trust/1", "keys": list(entries) or [issuer_entry()]}


def trust(*entries: dict[str, Any]):  # noqa: ANN201
    return load_trust(trust_doc(*entries))


def envelope(
    *,
    post_id: str = "0123456789ab",
    caption: str = CAPTION,
    slot: datetime | None = None,
    expires: datetime | None = None,
    account_id: str = "fb-main",
    native: str = PAGE,
    platform: str = "facebook_page",
    operation: str = "schedule_post",
    route: str = "graph_native_schedule",
    media: list[str] | None = None,
) -> dict[str, Any]:
    slot = SLOT if slot is None else slot
    raw = caption.encode("utf-8")
    return {
        "binding_id": f"fixture-brand/{account_id}",
        "caption_bytes": len(raw),
        "caption_sha256": hashlib.sha256(raw).hexdigest(),
        "envelope_version": "social-ops-approval/1",
        "expires_utc": (expires or slot).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "format": "text",
        "instance_id": "fixture-brand",
        "language": "en",
        "media": media or [],
        "operation": operation,
        "packet_revision": "a" * 64,
        "platform": platform,
        "policy_decision": {"action": operation, "counsel_sha256": None, "material_questions": [], "packs": []},
        "post_id": post_id,
        "public_fields": {
            "ai_label": False,
            "alt_text": [],
            "interaction": "platform_default",
            "links": [],
            "promotional": False,
            "visibility": "public",
        },
        "rights_evidence": [],
        "route": route,
        "slot_id": "fixture-slot",
        "slot_local": slot.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "slot_utc": slot.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "target": {"account_id": account_id, "account_platform_id": native, "comment_id": None, "parent_post_id": None},
        "timezone": "UTC",
    }


def op_key(env: dict[str, Any]) -> str:
    return "/".join((env["instance_id"], env["target"]["account_id"], env["post_id"], env["operation"]))


def page_record(
    env: dict[str, Any] | None = None,
    *,
    key: FacadeKey = KEY,
    sequence: int = 1,
    supersedes: str | None = None,
    actor: str = APPROVER,
    approved_at: datetime | None = None,
    **attestation: Any,
) -> dict[str, Any]:
    """A record exactly as `social_review.sign_record` builds one."""
    env = copy.deepcopy(env) if env is not None else envelope()
    approved_at = NOW - timedelta(minutes=5) if approved_at is None else approved_at
    att: dict[str, Any] = {
        "kind": "approve",
        "envelope_sha256": canonical_digest(env),
        "operation_key": op_key(env),
        "sequence": sequence,
        "supersedes": supersedes,
        "actor": actor,
        "issuer": ISSUER,
        "key_id": key.key_id,
        "approved_at": approved_at.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "evidence": {"surface": "facade-review-page", "packet_revision": env["packet_revision"], "scope": "fixture"},
        "presence": "entra-signin+review-page-click",
    }
    att.update(attestation)
    return {
        "record_version": "social-ops-approval-record/1",
        "envelope": env,
        "attestation": att,
        "signature_b64": base64.b64encode(key.sign(canonical_json(att))).decode("ascii"),
    }


def decision(
    rec: dict[str, Any] | None = None,
    *,
    seq: int = 1,
    caption: str | None = CAPTION,
    grant_active: bool = True,
    outcome: str = "approve",
) -> PageDecision:
    rec = rec if rec is not None or outcome != "approve" else page_record()
    return PageDecision(
        seq=seq,
        outcome=outcome,
        record=rec,
        caption=caption,
        grant_active=grant_active,
        post_id=(rec or {}).get("envelope", {}).get("post_id"),
    )


def feed_item(dec: PageDecision) -> dict[str, Any]:
    """One decision as `social_review_publisher_feed` returns it."""
    return {
        "seq": dec.seq,
        "post_id": dec.post_id,
        "outcome": dec.outcome,
        "record": dec.record,
        "caption": dec.caption,
        "grant_active": dec.grant_active,
    }


class FakeFeed:
    """The facade's feed over a list of decisions, 200 per page, after a cursor."""

    def __init__(self, decisions: list[PageDecision], *, page: int = 200) -> None:
        self.decisions = decisions
        self.page = page
        self.calls: list[int] = []

    async def after(self, scope: str, instance_id: str, after_seq: int) -> object:
        self.calls.append(after_seq)
        rows = [d for d in self.decisions if d.seq > after_seq][: self.page]
        return {
            "decisions": [feed_item(d) for d in rows],
            "next_after": max([d.seq for d in rows], default=after_seq),
        }


class MemoryCursors:
    def __init__(self) -> None:
        self.values: dict[tuple[str, str, str], int] = {}

    async def get_cursor(self, scope: str, instance_id: str, binding_id: str) -> int:
        return self.values.get((scope, instance_id, binding_id), 0)

    async def advance_cursor(self, scope: str, instance_id: str, binding_id: str, *, expected: int, to: int) -> bool:
        key = (scope, instance_id, binding_id)
        if self.values.get(key, 0) != expected:
            return False
        self.values[key] = to
        return True
