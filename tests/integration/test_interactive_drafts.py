"""Prove stage-only access and promotion with the actual database grants."""

from datetime import datetime, timezone
from pathlib import Path

import pytest

from linkedin_publish.manifest import PublishManifest
from linkedin_publish.postgres import PostgresBindingStore, PostgresPublicationStore
from linkedin_publish.store import ApprovalRecord, StoreConflict
from tests.integration.conftest import asyncpg, dsn
from tests.integration.test_bindings import binding

pytestmark = pytest.mark.integration


async def test_runtime_stages_atomically_and_only_writer_promotes(pool) -> None:  # noqa: ANN001
    manifest = PublishManifest.model_validate_json(
        (Path(__file__).parents[1] / "fixtures/publish-manifest.valid.json").read_bytes()
    )
    first, second = manifest.publications
    account = binding(binding_id=first.binding_id, author_urn=first.author_urn)
    await PostgresBindingStore(pool).register(account)
    async with (
        asyncpg.create_pool(
            dsn(), min_size=1, max_size=2, server_settings={"role": "linkedin_publish_runtime"}
        ) as runtime,
        asyncpg.create_pool(
            dsn(), min_size=1, max_size=2, server_settings={"role": "linkedin_publish_writer"}
        ) as writer,
    ):
        drafts = PostgresPublicationStore(runtime)
        invalid = second.model_copy(update={"binding_id": "other"})
        with pytest.raises(StoreConflict):
            await drafts.stage_manifest(account, manifest.model_copy(update={"publications": (first, invalid)}))
        assert await pool.fetchval("SELECT count(*) FROM linkedin_publish.interactive_drafts") == 0
        records = await drafts.stage_manifest(account, manifest)
        assert await drafts.stage_manifest(account, manifest) == records
        record = records[0]
        assert await drafts.get_publication(record.publication_id) is None
        assert await drafts.get_approval(record.publication_id) is None
        approval = ApprovalRecord(
            approval_id="review-1",
            payload_digest=record.payload_digest,
            publication_id=record.publication_id,
            binding_id=account.binding_id,
            approved_by="operator",
            approved_at=datetime.now(timezone.utc),
        )
        with pytest.raises(asyncpg.InsufficientPrivilegeError):
            await drafts.approve_draft(approval)
        publisher = PostgresPublicationStore(writer)
        with pytest.raises(StoreConflict):
            await publisher.approve_draft(approval.model_copy(update={"payload_digest": "0" * 64}))
        await publisher.approve_draft(approval)
        assert await drafts.get_approval(record.publication_id) == approval
        assert (await drafts.get_publication(record.publication_id)).draft == record.draft
