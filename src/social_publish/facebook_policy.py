"""Facebook dispatch and withdrawal against the same reviewed run configuration."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from collections.abc import Mapping, Sequence
from datetime import datetime
from pathlib import Path
from typing import Any, cast

import yaml

from .errors import Refused
from .model import SocialBinding, SocialRecord


def _timestamp(value: object) -> datetime:
    try:
        timestamp = value if isinstance(value, datetime) else datetime.fromisoformat(str(value))
        if timestamp.utcoffset() is None:
            raise ValueError
        return timestamp
    except ValueError as exc:
        raise Refused("policy_invalid", "policy timestamps must include an explicit offset") from exc


def check_facebook_policy(entries: Sequence[Mapping[str, Any]], record: SocialRecord, now: datetime) -> None:
    """Compare the approved policy revision to the current decision for this instance."""
    matches = [entry for entry in entries if entry.get("instance_id") == record.key.campaign_id]
    if not matches:
        raise Refused("policy_missing", "no reviewed decision covers this Facebook instance")
    if len(matches) != 1:
        raise Refused("policy_invalid", "multiple decisions cover the same instance")
    entry = matches[0]
    if entry.get("status") == "frozen":
        raise Refused("policy_frozen", "the reviewed decision is frozen")
    if entry.get("status") != "active":
        raise Refused("policy_invalid", "the reviewed decision has no valid status")
    until = _timestamp(entry.get("valid_until"))
    if now >= until:
        raise Refused("policy_expired", "the reviewed decision has expired")
    actions = entry.get("actions")
    if not isinstance(actions, list) or record.operation not in actions:
        raise Refused("policy_action_not_cleared", "the reviewed decision does not cover this action")
    slot = record.payload.get("slot_utc")
    if slot is not None and _timestamp(slot) >= until:
        raise Refused("policy_slot_beyond_validity", "the Facebook slot exceeds the decision's validity")
    approved = (record.origin or {}).get("policy_sha256")
    if not isinstance(approved, str) or len(approved) != 64:
        raise Refused("policy_snapshot_missing", "this approval has no signed policy revision")
    if entry.get("decision_ref") != f"sha256:{approved}":
        raise Refused("policy_revised", "the current policy differs from the signed approval")


def _policy_text(source: str) -> str:
    """Resolve a reviewed GitHub branch at dispatch, even after a long confirmation prompt."""
    if not source.startswith("github:"):
        return Path(source).read_text(encoding="utf-8")
    match = re.fullmatch(r"github:([\w.-]+)/([\w.-]+)/([\w./-]+)@([\w.-]+)", source)
    if not match or ".." in match.group(3).split("/"):
        raise Refused("policy_invalid", "invalid GitHub policy source")
    owner, repo, path, branch = match.groups()
    gh = shutil.which("gh")
    if gh is None:
        raise Refused("policy_unreadable", "the GitHub CLI is unavailable")
    environment = {
        key: os.environ[key]
        for key in ("PATH", "HOME", "GH_CONFIG_DIR", "GH_TOKEN", "GITHUB_TOKEN")
        if key in os.environ
    }
    response = subprocess.run(  # noqa: S603 - fixed read-only command and validated source
        [
            gh,
            "api",
            "--hostname",
            "github.com",
            "-H",
            "Accept: application/vnd.github.raw+json",
            f"repos/{owner}/{repo}/contents/{path}?ref={branch}",
        ],
        check=True,
        capture_output=True,
        text=True,
        timeout=15,
        env=environment,
    )
    return response.stdout


def check_facebook_config(path: str | None, binding: SocialBinding, record: SocialRecord, now: datetime) -> None:
    if not path:
        raise Refused("policy_missing", "the reviewed Facebook run configuration is required")
    try:
        config = yaml.safe_load(_policy_text(path))
    except (OSError, UnicodeError, subprocess.SubprocessError, yaml.YAMLError) as exc:
        raise Refused("policy_unreadable", "cannot read the reviewed Facebook run configuration") from exc
    if not isinstance(config, dict):
        raise Refused("policy_invalid", "the run configuration must be a mapping")
    settings = cast(dict[str, object], config)
    if settings.get("platform") != "facebook_page" or settings.get("binding_id") != binding.binding_id:
        raise Refused("policy_binding_mismatch", "the run configuration must name this Facebook binding")
    entries = settings.get("policy")
    if not isinstance(entries, list):
        raise Refused("policy_invalid", "the run configuration needs a list of policy entries")
    if any(not isinstance(entry, dict) for entry in cast(list[object], entries)):
        raise Refused("policy_invalid", "each policy entry must be a mapping")
    check_facebook_policy(cast(list[dict[str, Any]], entries), record, now)
