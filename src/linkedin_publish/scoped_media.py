"""Read existing content-addressed media under a server-owned account scope."""

from __future__ import annotations

import asyncio
import hashlib
from collections.abc import AsyncIterator, Mapping
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Protocol

from .errors import ValidationFailure
from .media import DOCUMENT_MAX_BYTES


class ScopedStore(Protocol):
    def has_access(self, sha256: str, *, scope: str) -> bool: ...
    def describe(self, sha256: str) -> Mapping[str, object] | None: ...
    def fetch_to_file(self, sha256: str, dest: str | Path) -> int: ...


class ScopedAssetReader:
    def __init__(self, store: ScopedStore, *, subject_id: str, scope: str) -> None:
        if not subject_id or not scope:
            raise ValueError("an asset subject and media scope are required")
        self._store = store
        self._subject = subject_id
        self._scope = scope

    def _size(self, subject_id: str, sha256: str) -> int:
        if subject_id != self._subject or not self._store.has_access(sha256, scope=self._scope):
            raise PermissionError("asset is outside the account's media scope")
        metadata = self._store.describe(sha256)
        if metadata is None:
            raise FileNotFoundError("approved asset unavailable")
        size = metadata.get("size")
        if type(size) is not int or not 0 < size <= DOCUMENT_MAX_BYTES:
            raise ValidationFailure("asset size is outside the supported range")
        return size

    async def head(self, subject_id: str, sha256: str) -> tuple[int, str | None]:
        return await asyncio.to_thread(self._size, subject_id, sha256), None

    def _download(self, subject_id: str, sha256: str, dest: Path) -> None:
        size = self._size(subject_id, sha256)
        self._store.fetch_to_file(sha256, dest)
        if dest.stat().st_size != size:
            raise ValidationFailure("asset size changed since approval")
        with dest.open("rb") as file:
            if hashlib.file_digest(file, "sha256").hexdigest() != sha256:
                raise ValidationFailure("asset bytes differ from the approved digest")

    async def stream(self, subject_id: str, sha256: str) -> AsyncIterator[bytes]:
        with TemporaryDirectory() as directory:
            path = Path(directory) / "asset"
            await asyncio.to_thread(self._download, subject_id, sha256, path)
            with path.open("rb") as file:
                while chunk := await asyncio.to_thread(file.read, 64 * 1024):
                    yield chunk
