"""The Meta canary on the operator CLI: inspect --record → commission → publish-due → enable.

The database and Graph are replaced at the CLI's seams (`_social_store`,
`_social_binding_store`, `_http_client`), the way `test_cli_commission.py` walks
the LinkedIn route. Synchronous on purpose: the CLI calls `asyncio.run` itself.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest
from click.testing import CliRunner

from linkedin_publish import cli
from social_publish import InMemorySocialBindingStore, InMemorySocialStore, SocialBinding
from tests.social_fakes import TOKEN, FakeGraph, approval_for, meta_binding, meta_payload, record_for

pytestmark = pytest.mark.contract

DSN = ["--dsn", "postgres://unused"]
ACTOR = "fixture-operator"


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> dict[str, object]:
    """A registered, DISABLED Facebook binding (all unknown), one approved due canary, a fake Graph."""
    now = datetime.now(UTC)
    binding = meta_binding(publish_enabled=False)
    bindings = InMemorySocialBindingStore([binding])
    ledger = InMemorySocialStore([binding])
    graph = FakeGraph()
    debug: dict[str, object] = {"expires_at": 0}
    record = record_for(
        binding,
        meta_payload(slot=now + timedelta(hours=2)),
        publication_id="canary-1",
        scheduled_at=now - timedelta(minutes=5),
        expires_at=now + timedelta(hours=1),
    )
    record = record.model_copy(update={"origin": {"policy_sha256": "b" * 64}})
    config = tmp_path / "reviewed.json"
    config.write_text(
        json.dumps(
            {
                "binding_id": binding.binding_id,
                "platform": "facebook_page",
                "policy": [
                    {
                        "instance_id": record.key.campaign_id,
                        "decision_ref": "sha256:" + "b" * 64,
                        "actions": ["schedule_post"],
                        "status": "active",
                        "valid_until": (now + timedelta(days=1)).isoformat(),
                    }
                ],
            }
        )
    )
    monkeypatch.setenv("RUN_CONFIG", str(config))
    asyncio.run(ledger.import_intent(record, approval_for(record), actor=ACTOR, at=now))

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/debug_token"):
            data = {"app_id": binding.app_id, "is_valid": True, "scopes": ["pages_manage_posts"], **debug}
            return httpx.Response(200, json={"data": data})
        return graph.handler(request)

    @asynccontextmanager
    async def fake_ledger(_dsn: str) -> AsyncIterator[InMemorySocialStore]:
        yield ledger

    @asynccontextmanager
    async def fake_bindings(_dsn: str) -> AsyncIterator[InMemorySocialBindingStore]:
        yield bindings

    monkeypatch.setattr(cli, "_social_store", fake_ledger)
    monkeypatch.setattr(cli, "_social_binding_store", fake_bindings)
    monkeypatch.setattr(cli, "_http_client", lambda: httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    monkeypatch.setenv("META_ACCESS_TOKEN", TOKEN)
    monkeypatch.setenv("META_CREDENTIAL_VERSION", "v1")
    return {"bindings": bindings, "ledger": ledger, "graph": graph, "record": record, "debug": debug}


def run(*args: str, stdin: str = "y\n") -> tuple[int, str]:
    result = CliRunner().invoke(cli.main, [*args, *DSN], input=stdin)
    return result.exit_code, result.output


def binding_of(world: dict[str, object]) -> SocialBinding:
    found = asyncio.run(world["bindings"].get("bind-facebook_page"))  # type: ignore[attr-defined]
    assert found is not None
    return found


def commission(world: dict[str, object], *extra: str) -> list[str]:
    digest = world["record"].payload_digest  # type: ignore[attr-defined]
    return [
        "meta", "commission", "--publication", "canary-1", "--binding", "bind-facebook_page", "--digest", digest,
        "--operation", "schedule_post", "--format", "text", "--actor", ACTOR, *extra,
    ]  # fmt: skip


SEND = ["meta", "publish-due", "--binding", "bind-facebook_page", "--publication", "canary-1", "--actor", ACTOR]
ENABLE = [
    "meta", "enable", "--binding", "bind-facebook_page", "--operation", "schedule_post", "--format", "text",
    "--evidence", "canary-1",
]  # fmt: skip
INSPECT = ["meta", "inspect", "--binding", "bind-facebook_page"]


@pytest.mark.parametrize("kind", ["missing", "frozen", "expired", "revised"])
def test_facebook_commissioning_reads_current_policy_before_sending(
    world: dict[str, object], monkeypatch: pytest.MonkeyPatch, tmp_path: Path, kind: str
) -> None:
    assert run(*commission(world))[0] == 0
    policy = {
        "instance_id": "fixture-brand",
        "decision_ref": "sha256:" + "a" * 64,
        "actions": ["schedule_post"],
        "status": "active",
        "valid_until": (datetime.now(UTC) + timedelta(days=1)).isoformat(),
    }
    if kind == "frozen":
        policy["status"] = "frozen"
    if kind == "expired":
        policy["valid_until"] = "2020-01-01T00:00:00Z"
    path = tmp_path / "policy.json"
    if kind != "missing":
        path.write_text(
            json.dumps({"binding_id": "bind-facebook_page", "platform": "facebook_page", "policy": [policy]})
        )
    monkeypatch.setenv("RUN_CONFIG", str(path))
    code, out = run(*SEND)
    expected = {"missing": "policy_unreadable", "frozen": "policy_frozen",
                "expired": "policy_expired", "revised": "policy_revised"}
    assert code == 1 and expected[kind] in out
    assert world["graph"].writes() == []  # type: ignore[attr-defined]


def test_remote_policy_is_loaded_after_confirmation(world: dict[str, object], monkeypatch: pytest.MonkeyPatch) -> None:
    import subprocess

    from social_publish import facebook_policy

    calls = []

    def unavailable(args, **kwargs):  # noqa: ANN001, ANN003, ANN202
        calls.append(args)
        raise subprocess.TimeoutExpired(args, 15)

    monkeypatch.setattr(facebook_policy.shutil, "which", lambda _: "/fixture/gh")
    monkeypatch.setattr(facebook_policy.subprocess, "run", unavailable)
    monkeypatch.setenv("RUN_CONFIG", "github:example/control/config/organic.yaml@main")
    assert run(*commission(world))[0] == 0
    assert run(*SEND, stdin="n\n")[0] != 0 and not calls
    code, out = run(*SEND)
    assert code == 1 and "policy_unreadable" in out
    assert calls[0][-1] == "repos/example/control/contents/config/organic.yaml?ref=main"
    assert world["graph"].writes() == []  # type: ignore[attr-defined]


def test_the_whole_meta_canary_route(world: dict[str, object]) -> None:
    code, out = run(*INSPECT, "--record", "--dry-run")
    assert code == 0 and "dry run" in out and binding_of(world).token_observed_at is None

    code, out = run(*INSPECT, "--record")
    assert code == 0, out
    assert "explicit no-expiry evidence" in out and binding_of(world).token_never_expires

    code, out = run("meta", "status", "--binding", "bind-facebook_page", "--json")
    assert code == 0 and json.loads(out)["token"]["token_never_expires"] is True

    code, out = run(*commission(world, "--dry-run"))
    assert code == 0 and "dry run" in out
    assert asyncio.run(world["ledger"].get_grant("canary-1")) is None  # type: ignore[attr-defined]
    code, out = run(*commission(world))
    assert code == 0 and "granted grant_" in out, out

    code, out = run(*SEND, "--dry-run")
    assert code == 0 and world["graph"].writes() == []  # type: ignore[attr-defined]
    code, out = run(*SEND)
    assert code == 0, out
    assert "scheduled  canary-1" in out and "next: check it on Meta, then `meta enable" in out
    assert len(world["graph"].writes()) == 1  # type: ignore[attr-defined]

    code, out = run(*ENABLE, "--dry-run")
    assert code == 0 and "unknown  ->  enabled" in out and binding_of(world).publish_enabled is False
    code, out = run(*ENABLE)
    assert code == 0, out
    enabled = binding_of(world)
    assert enabled.publish_enabled and enabled.capability_state("schedule_post", "text") == "enabled"
    assert enabled.capability_state("schedule_post", "feed_image") == "unknown"


def test_publish_due_without_a_grant_sends_nothing(world: dict[str, object]) -> None:
    code, out = run(*SEND)
    assert code == 1 and "publish_disabled" in out
    assert world["graph"].writes() == []  # type: ignore[attr-defined]


def test_publish_due_as_another_actor_cannot_use_the_grant(world: dict[str, object]) -> None:
    assert run(*commission(world))[0] == 0
    code, out = run("meta", "publish-due", "--binding", "bind-facebook_page", "--publication", "canary-1",
                    "--actor", "someone-else")  # fmt: skip
    assert code == 1 and "publish_disabled" in out
    assert world["graph"].writes() == []  # type: ignore[attr-defined]


def test_commission_refuses_another_format_and_a_wrong_digest(world: dict[str, object]) -> None:
    args = commission(world)
    args[args.index("text")] = "feed_image"
    code, out = run(*args)
    assert code == 1 and "would license nothing" in out
    args = commission(world)
    args[args.index("--digest") + 1] = "f" * 64
    code, out = run(*args)
    assert code == 1 and "what you reviewed is not what is stored" in out
    assert asyncio.run(world["ledger"].get_grant("canary-1")) is None  # type: ignore[attr-defined]


def test_enable_without_a_receipt_is_refused(world: dict[str, object]) -> None:
    assert run(*INSPECT, "--record")[0] == 0
    code, out = run(*ENABLE)
    assert code == 1 and "REFUSED" in out and "receipt" in out
    assert binding_of(world).publish_enabled is False


def test_inspect_refuses_to_record_a_reading_without_an_expiry_fact(world: dict[str, object]) -> None:
    world["debug"].update({"expires_at": 0, "is_valid": False})  # type: ignore[attr-defined]
    code, out = run(*INSPECT, "--record")
    assert code == 1 and "records nothing" in out
    assert binding_of(world).token_observed_at is None


def test_inspect_and_status_report_a_measured_expiry_and_its_warning(world: dict[str, object]) -> None:
    soon = datetime.now(UTC) + timedelta(days=3)
    world["debug"]["expires_at"] = int(soon.timestamp())  # type: ignore[index]
    assert run(*INSPECT, "--record")[0] == 0
    code, out = run("meta", "status", "--binding", "bind-facebook_page", "--json")
    report = json.loads(out)
    assert code == 0 and report["token"]["expiry_warning"]["code"] == "token_expires_soon"


def test_inspect_refuses_a_credential_of_another_version(
    world: dict[str, object], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("META_CREDENTIAL_VERSION", "v9")
    code, out = run(*INSPECT)
    assert code == 2 and "names 'v1'" in out


def test_the_meta_verbs_refuse_a_linkedin_binding(world: dict[str, object]) -> None:
    from social_publish.adapters.linkedin import neutral_binding
    from tests.conftest import binding as li_binding

    li = neutral_binding(li_binding())
    world["bindings"]._bindings[li.binding_id] = li  # type: ignore[attr-defined]  # noqa: SLF001
    code, out = run("meta", "status", "--binding", li.binding_id)
    assert code == 1 and "use the `account` verbs" in out


# ------------------------------------------------------------ meta cancel ----

CANCEL = ["meta", "cancel", "--binding", "bind-facebook_page", "--publication", "canary-1", "--actor", ACTOR]


def _scheduled(world: dict[str, object]) -> None:
    assert run(*commission(world))[0] == 0
    code, out = run(*SEND)
    assert code == 0 and "scheduled  canary-1" in out, out


def _ledger_state(world: dict[str, object]) -> str:
    stored = asyncio.run(world["ledger"].get("canary-1"))  # type: ignore[attr-defined]
    return stored.state


def test_cancel_withdraws_the_scheduled_post_and_reads_both_sides_back(world: dict[str, object]) -> None:
    _scheduled(world)
    graph = world["graph"]
    assert len(graph.scheduled) == 1  # type: ignore[attr-defined]
    code, out = run(*CANCEL, "--dry-run")
    assert code == 0 and "dry run" in out and _ledger_state(world) == "scheduled"
    code, out = run(*CANCEL)
    assert code == 0, out
    assert "cancelled  canary-1" in out and "remote scheduled object gone  yes" in out
    assert graph.scheduled == {}  # type: ignore[attr-defined]
    assert [c for c in graph.writes() if c.method == "DELETE"]  # type: ignore[attr-defined]
    assert _ledger_state(world) == "cancelled"


def test_cancel_exits_nonzero_when_meta_keeps_the_post(world: dict[str, object]) -> None:
    """Negative control: the remote object survives the DELETE, so the verb must not report success."""
    _scheduled(world)
    graph = world["graph"]
    graph._delete = lambda node: {"success": True}  # type: ignore[attr-defined,method-assign]
    code, out = run(*CANCEL)
    assert code == 1 and "cancel_failed" in out and "cancelled  canary-1" not in out
    assert len(graph.scheduled) == 1  # type: ignore[attr-defined]
    assert _ledger_state(world) == "scheduled"


def test_cancel_refuses_a_post_that_already_went_live(world: dict[str, object]) -> None:
    """F79 negative control: the old code DELETEd the public post and reported it cancelled."""
    _scheduled(world)
    graph = world["graph"]
    graph.go_live(next(iter(graph.scheduled)))  # type: ignore[attr-defined]
    code, out = run(*CANCEL)
    assert code == 1 and "ALREADY PUBLISHED" in out and "cancelled  canary-1" not in out
    assert not [c for c in graph.writes() if c.method == "DELETE"]  # type: ignore[attr-defined]
    assert len(graph.published) == 1  # type: ignore[attr-defined]
    assert _ledger_state(world) == "scheduled"


def test_cancel_exits_nonzero_when_the_readback_disagrees(
    world: dict[str, object], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The adapter said cancelled, but the independent read-back still lists the object."""
    from social_publish import MetaGraphAdapter

    _scheduled(world)

    async def still_listed(self: object, binding: object, record: object) -> bool:
        return True

    monkeypatch.setattr(MetaGraphAdapter, "is_scheduled", still_listed)
    code, out = run(*CANCEL)
    assert code == 5 and "READ-BACK MISMATCH" in out


def test_cancel_refuses_an_unsent_state_it_cannot_withdraw_and_the_wrong_binding(world: dict[str, object]) -> None:
    code, out = run(*CANCEL)  # still pending: nothing remote, the ledger row is cancelled
    assert code == 0 and "not applicable (no remote object)" in out and _ledger_state(world) == "cancelled"
    code, out = run(*CANCEL)  # already cancelled: no longer withdrawable
    assert code == 1 and "NOT CANCELLED" in out
    code, out = run("meta", "cancel", "--binding", "bind-other", "--publication", "canary-1", "--actor", ACTOR)
    assert code == 1


def test_cancel_takes_the_token_from_the_environment_only(
    world: dict[str, object], monkeypatch: pytest.MonkeyPatch
) -> None:
    _scheduled(world)
    monkeypatch.delenv("META_ACCESS_TOKEN")
    code, out = run(*CANCEL)
    assert code == 2 and "META_ACCESS_TOKEN" in out
    assert _ledger_state(world) == "scheduled"
    code, out = run(*CANCEL, "--token", TOKEN)
    assert code == 2 and TOKEN not in out  # no such option; the value is never echoed
