"""No outgoing requests or cloud credentials are needed to test approved bytes."""

import hashlib
from pathlib import Path

import pytest

from linkedin_publish.errors import ValidationFailure
from linkedin_publish.media import check_upload_destination
from linkedin_publish.scoped_media import ScopedAssetReader


class Store:
    def __init__(self, data: bytes) -> None:
        self.data = data
        self.fetches = 0

    def has_access(self, sha256: str, *, scope: str) -> bool:
        return scope == "account-media"

    def describe(self, sha256: str) -> dict[str, object]:
        return {"size": len(self.data)}

    def fetch_to_file(self, sha256: str, dest: str | Path) -> int:
        self.fetches += 1
        return Path(dest).write_bytes(self.data)


async def test_checks_entire_file_before_first_chunk_and_refuses_wrong_scope() -> None:
    data = b"image" * 30000
    digest = hashlib.sha256(data).hexdigest()
    store = Store(data)
    reader = ScopedAssetReader(store, subject_id="member", scope="account-media")
    assert b"".join([block async for block in reader.stream("member", digest)]) == data
    with pytest.raises(PermissionError):
        await anext(reader.stream("other", digest))
    denied = ScopedAssetReader(store, subject_id="member", scope="different")
    with pytest.raises(PermissionError):
        await anext(denied.stream("member", digest))
    assert store.fetches == 1
    store.data = data[:-1] + b"x"
    with pytest.raises(ValidationFailure, match="digest"):
        await anext(reader.stream("member", digest))


@pytest.mark.parametrize("address", ["https://assets.example.org/upload", "https://www.linkedin.com:444/upload"])
def test_only_documented_upload_origins(address: str) -> None:
    with pytest.raises(ValidationFailure, match="origins"):
        check_upload_destination(address)
