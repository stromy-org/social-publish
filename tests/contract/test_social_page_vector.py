"""The three implementations agree on one facade-signed page approval (ORG-PLAN-652 C6b).

`tests/fixtures/social/page-approval-vector.json` is byte-identical to comms-mcp
`social-ops/assets/fixtures/approval/page-approval-vector.json` (at 93d7969), which
the facade's own suite (stromy-workflows-mcp `test_social_review.py`) also verifies.
Its ES256 key is a test key, not a credential.
"""

from __future__ import annotations

import copy
import hashlib
import json
from datetime import datetime
from pathlib import Path

import pytest

from social_publish import ApprovalRefused, canonical_digest, canonical_json, load_trust, verify_record

pytestmark = [pytest.mark.contract]

VECTOR = json.loads((Path(__file__).parents[1] / "fixtures" / "social" / "page-approval-vector.json").read_text())
NOW = datetime.fromisoformat(VECTOR["now"].replace("Z", "+00:00"))


def test_the_facade_vector_verifies_with_the_same_digests() -> None:
    record = VECTOR["record"]
    assert canonical_digest(record["envelope"]) == VECTOR["envelope_sha256"]
    assert hashlib.sha256(canonical_json(record["attestation"])).hexdigest() == VECTOR["attestation_sha256"]
    trust = load_trust(VECTOR["trust"])
    attestation = verify_record(record, trust, VECTOR["instance"], NOW)
    assert trust[attestation["key_id"]].role == "issuer"
    assert attestation["issuer"] == "stromy-workflows-facade" and attestation["kind"] == "approve"


@pytest.mark.parametrize(
    ("path", "value"),
    [
        (("envelope", "slot_utc"), "2026-12-08T12:00:00Z"),
        (("attestation", "approved_at"), "2026-12-03T08:59:59Z"),
        (("attestation", "actor"), "entra:11111111-1111-4111-8111-111111111111:33333333-3333-4333-8333-333333333333"),
    ],
)
def test_any_changed_byte_of_the_vector_is_refused(path: tuple[str, str], value: str) -> None:
    record = copy.deepcopy(VECTOR["record"])
    record[path[0]][path[1]] = value
    with pytest.raises(ApprovalRefused):
        verify_record(record, load_trust(VECTOR["trust"]), VECTOR["instance"], NOW)
