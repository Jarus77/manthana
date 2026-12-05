"""Object store abstraction for raw transcripts released on explicit approval.

Local pilots share ``FileObjectStore`` between processes. Old memory-only bytes
cannot be recovered after restart. Their database pointers remain valid keys and
reads follow the existing missing-source path. Hosted deployments use S3-compatible storage
(MinIO self-hosted, or AWS S3 / GCS / R2) via ``S3ObjectStore`` (boto3 — an
optional dependency).

SPDX-License-Identifier: AGPL-3.0-or-later
"""

from __future__ import annotations

import hashlib
import os
from pathlib import Path
from typing import Protocol, runtime_checkable

from filelock import FileLock, Timeout

from .config import ServerConfig


@runtime_checkable
class ObjectStore(Protocol):
    def put(self, key: str, data: bytes) -> str:
        """Store bytes under ``key``; return the key."""
        ...

    def get(self, key: str) -> bytes | None:
        """Fetch bytes for ``key`` (None if absent)."""
        ...

    def delete(self, key: str) -> bool:
        """Remove ``key``. True when it is gone afterwards (including when it was
        already absent — delete is idempotent); False when the backend refused."""
        ...


class InMemoryObjectStore:
    def __init__(self) -> None:
        self._objects: dict[str, bytes] = {}

    def put(self, key: str, data: bytes) -> str:
        self._objects[key] = data
        return key

    def get(self, key: str) -> bytes | None:
        return self._objects.get(key)

    def delete(self, key: str) -> bool:
        self._objects.pop(key, None)
        return True


class FileObjectStore:
    """Private raw bytes on a filesystem shared by the API and worker."""

    def __init__(self, root: Path) -> None:
        self.root = root.expanduser().resolve()
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        # A pilot has one staging slot. The OS releases the writer's lock on
        # process death, including when the API and worker start independently.
        self._pending = self.root / ".manthana-upload.pending"
        self._lock = FileLock(self.root / ".manthana-upload.lock", mode=0o600,
                              fallback_to_soft=False)
        if self._pending.exists():
            try:
                with self._lock.acquire(timeout=0):
                    self._pending.unlink(missing_ok=True)
            except Timeout:
                pass  # A live writer or deleter owns cleanup.

    def _path(self, key: str) -> Path:
        return self.root / hashlib.sha256(key.encode("utf-8")).hexdigest()

    def put(self, key: str, data: bytes) -> str:
        dest = self._path(key)
        with self._lock:
            self._pending.unlink(missing_ok=True)
            fd = os.open(self._pending, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            try:
                with os.fdopen(fd, "wb") as temp:
                    temp.write(data)
                os.replace(self._pending, dest)
            finally:
                self._pending.unlink(missing_ok=True)
        return key

    def get(self, key: str) -> bytes | None:
        try:
            return self._path(key).read_bytes()
        except FileNotFoundError:
            return None

    def delete(self, key: str) -> bool:
        try:
            with self._lock:
                # Another process may have died since this store was opened.
                self._pending.unlink(missing_ok=True)
                self._path(key).unlink(missing_ok=True)
        except OSError:
            return False
        return True


class S3ObjectStore:
    """S3-compatible store (boto3). Bucket must already exist.

    ``endpoint_url`` targets a non-AWS S3 (e.g. self-hosted MinIO at
    http://minio:9000); without it boto3 talks to AWS. Credentials come from the
    explicit access/secret keys when given, else boto3's normal chain
    (AWS_ACCESS_KEY_ID / instance role / etc.).
    """

    def __init__(
        self,
        bucket: str,
        *,
        endpoint_url: str | None = None,
        access_key: str | None = None,
        secret_key: str | None = None,
        client: object | None = None,
    ) -> None:
        self.bucket = bucket
        if client is None:
            import boto3  # type: ignore[import-untyped]

            kwargs: dict[str, str] = {}
            if endpoint_url:
                kwargs["endpoint_url"] = endpoint_url
            if access_key and secret_key:
                kwargs["aws_access_key_id"] = access_key
                kwargs["aws_secret_access_key"] = secret_key
            client = boto3.client("s3", **kwargs)
        self._client = client

    def put(self, key: str, data: bytes) -> str:
        self._client.put_object(Bucket=self.bucket, Key=key, Body=data)  # type: ignore[attr-defined]
        return key

    def get(self, key: str) -> bytes | None:
        try:
            resp = self._client.get_object(Bucket=self.bucket, Key=key)  # type: ignore[attr-defined]
        except Exception:  # noqa: BLE001 - missing key / client error
            return None
        return resp["Body"].read()

    def delete(self, key: str) -> bool:
        # S3 DeleteObject is idempotent (deleting an absent key succeeds), so a
        # raised exception here means a real failure — permissions, network — and
        # the caller must NOT then drop the DB rows that point at this blob.
        try:
            self._client.delete_object(Bucket=self.bucket, Key=key)  # type: ignore[attr-defined]
        except Exception:  # noqa: BLE001 - permissions / network: report, don't raise
            return False
        return True


def make_object_store(config: ServerConfig) -> ObjectStore:
    if config.object_store == "s3":
        if not config.s3_bucket:
            raise ValueError("MANTHANA_SERVER_S3_BUCKET required for object_store=s3")
        return S3ObjectStore(
            config.s3_bucket,
            endpoint_url=config.s3_endpoint_url,
            access_key=config.s3_access_key,
            secret_key=config.s3_secret_key,
        )
    if config.object_store == "filesystem":
        if not config.raw_dir:
            raise ValueError("MANTHANA_SERVER_RAW_DIR required for object_store=filesystem")
        return FileObjectStore(Path(config.raw_dir))
    if config.object_store == "memory":
        return InMemoryObjectStore()
    raise ValueError("MANTHANA_SERVER_OBJECT_STORE must be filesystem, s3, or memory")


__all__ = [
    "ObjectStore", "InMemoryObjectStore", "FileObjectStore", "S3ObjectStore", "make_object_store",
]
