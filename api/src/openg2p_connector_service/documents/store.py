"""Registry document store: S3 object (Garage / any S3 API) + ``g2p_registry_documents`` row.

Mirrors what the registry's own document handler does (object key is a
``uuid4().hex``-shaped store id, one catalog row per object). Ids are derived
deterministically from the document's stable key so a retried / replayed run
reuses the already-uploaded document instead of creating a duplicate.
"""

from __future__ import annotations

import logging
import uuid
from abc import ABC, abstractmethod
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from .fetchers import FetchedDocument

_logger = logging.getLogger("connector.documents.store")

# Fixed namespace so ids are stable across deployments of the connector.
_DOC_NAMESPACE = uuid.UUID("5d8e0c2a-6f0b-4b7e-9a51-3c1d2f7e8a90")

_engines: dict[str, Any] = {}
_buckets_ready: set[tuple[str, str]] = set()

# Registry DocumentBucket values usable for record documents.
REGISTRY_DOCUMENT_BUCKETS = frozenset({"documents", "default"})


def document_ids_for(stable_key: str) -> tuple[str, str]:
    """Return ``(document_id, document_store_id)`` for a stable key."""
    doc_uuid = uuid.uuid5(_DOC_NAMESPACE, stable_key)
    store_uuid = uuid.uuid5(_DOC_NAMESPACE, f"store:{stable_key}")
    return str(doc_uuid), store_uuid.hex


def _async_dsn(dsn: str) -> str:
    for prefix in ("postgresql://", "postgres://"):
        if dsn.startswith(prefix):
            return "postgresql+asyncpg://" + dsn[len(prefix):]
    return dsn


def _engine_for(dsn: str):
    from sqlalchemy.ext.asyncio import create_async_engine

    dsn = _async_dsn(dsn)
    engine = _engines.get(dsn)
    if engine is None:
        engine = create_async_engine(dsn, pool_pre_ping=True, pool_size=2, max_overflow=2)
        _engines[dsn] = engine
    return engine


async def dispose_engines() -> None:
    for engine in list(_engines.values()):
        await engine.dispose()
    _engines.clear()


@dataclass
class StoredDocument:
    document_id: str
    document_store_id: str
    bucket: str
    filename: str
    reused: bool = False


class DocumentStore(ABC):
    @abstractmethod
    async def get_existing(self, document_id: str) -> StoredDocument | None:
        ...

    @abstractmethod
    async def put(self, stable_key: str, doc: FetchedDocument) -> StoredDocument:
        ...


@dataclass
class StorageSettings:
    s3_endpoint: str
    s3_access_key: str
    s3_secret_key: str
    s3_secure: bool
    s3_region: str
    bucket: str
    registry_db_dsn: str
    created_by: str = "connector"

    @classmethod
    def resolve(cls, overrides: dict[str, Any], settings: Any) -> "StorageSettings | None":
        """Credentials, endpoint and DSN come only from service settings;
        connector config may override ``bucket`` and ``created_by``."""
        endpoint = str(getattr(settings, "s3_endpoint", "") or "").strip()
        access = str(getattr(settings, "s3_access_key", "") or "").strip()
        secret = str(getattr(settings, "s3_secret_key", "") or "").strip()
        dsn = str(getattr(settings, "registry_db_dsn", "") or "").strip()
        host = endpoint.split("://", 1)[-1].split(":", 1)[0].strip("/")
        if not (host and access and secret and dsn):
            return None
        bucket = str(
            overrides.get("bucket")
            or getattr(settings, "s3_documents_bucket", "")
            or "documents"
        )
        if bucket not in REGISTRY_DOCUMENT_BUCKETS:
            raise ValueError(
                f"document bucket {bucket!r} is not one the registry resolves "
                f"(physical name == DocumentBucket value): {sorted(REGISTRY_DOCUMENT_BUCKETS)}"
            )
        return cls(
            s3_endpoint=endpoint,
            s3_access_key=access,
            s3_secret_key=secret,
            s3_secure=bool(getattr(settings, "s3_secure", False)),
            s3_region=str(getattr(settings, "s3_region", "") or "us-east-1"),
            bucket=bucket,
            registry_db_dsn=dsn,
            created_by=str(overrides.get("created_by") or "connector"),
        )


class RegistryDocumentStore(DocumentStore):
    def __init__(self, cfg: StorageSettings):
        self._cfg = cfg

    def _endpoint_url(self) -> str:
        endpoint = self._cfg.s3_endpoint.rstrip("/")
        if endpoint.startswith(("http://", "https://")):
            return endpoint
        return ("https://" if self._cfg.s3_secure else "http://") + endpoint

    async def get_existing(self, document_id: str) -> StoredDocument | None:
        from sqlalchemy import text

        async with _engine_for(self._cfg.registry_db_dsn).connect() as conn:
            row = (
                await conn.execute(
                    text(
                        "SELECT document_id, document_store_id, bucket, source_filename "
                        "FROM g2p_registry_documents WHERE document_id = :id"
                    ),
                    {"id": document_id},
                )
            ).first()
        if row is None:
            return None
        return StoredDocument(
            document_id=row[0],
            document_store_id=row[1],
            bucket=row[2],
            filename=row[3],
            reused=True,
        )

    async def _upload(self, store_id: str, doc: FetchedDocument) -> None:
        import aiobotocore.session
        from botocore.config import Config

        session = aiobotocore.session.get_session()
        async with session.create_client(
            "s3",
            endpoint_url=self._endpoint_url(),
            aws_access_key_id=self._cfg.s3_access_key,
            aws_secret_access_key=self._cfg.s3_secret_key,
            region_name=self._cfg.s3_region,
            # Garage: path-style, SigV4 region must equal its s3_region, and no
            # flexible (CRC) checksums that older Garage versions reject.
            config=Config(
                signature_version="s3v4",
                s3={"addressing_style": "path"},
                request_checksum_calculation="when_required",
                response_checksum_validation="when_required",
            ),
        ) as client:
            await self._ensure_bucket(client)
            await client.put_object(
                Bucket=self._cfg.bucket,
                Key=store_id,
                Body=doc.content,
                ContentType=doc.content_type,
            )

    async def _ensure_bucket(self, client) -> None:
        """Like the registry handler: create the bucket on first use. Garage
        keys may lack create rights; then the bucket must be pre-provisioned
        (the commons Garage init job does that)."""
        key = (self._endpoint_url(), self._cfg.bucket)
        if key in _buckets_ready:
            return
        from botocore.exceptions import ClientError

        try:
            await client.head_bucket(Bucket=self._cfg.bucket)
        except ClientError as exc:
            code = str(exc.response.get("Error", {}).get("Code", ""))
            if code not in ("404", "NoSuchBucket", "NotFound"):
                raise
            await client.create_bucket(Bucket=self._cfg.bucket)
            _logger.info("Created bucket %s", self._cfg.bucket)
        _buckets_ready.add(key)

    async def _insert_catalog(self, document_id: str, store_id: str, filename: str) -> None:
        from sqlalchemy import text

        async with _engine_for(self._cfg.registry_db_dsn).begin() as conn:
            await conn.execute(
                text(
                    """
                    INSERT INTO g2p_registry_documents
                        (document_id, document_store_id, bucket, source_filename,
                         created_by, created_at)
                    VALUES (:document_id, :store_id, :bucket, :filename,
                            :created_by, :created_at)
                    ON CONFLICT (document_id) DO NOTHING
                    """
                ),
                {
                    "document_id": document_id,
                    "store_id": store_id,
                    "bucket": self._cfg.bucket,
                    "filename": filename,
                    "created_by": self._cfg.created_by,
                    "created_at": datetime.now(timezone.utc).replace(tzinfo=None),
                },
            )

    async def put(self, stable_key: str, doc: FetchedDocument) -> StoredDocument:
        document_id, store_id = document_ids_for(stable_key)
        # Upload first: a catalog row must never point at a missing object.
        # Re-uploading the same key is an idempotent overwrite.
        await self._upload(store_id, doc)
        await self._insert_catalog(document_id, store_id, doc.filename)
        _logger.info(
            "Stored document %s (%s, %d bytes) as document_id=%s",
            doc.filename,
            doc.content_type,
            len(doc.content),
            document_id,
        )
        return StoredDocument(
            document_id=document_id,
            document_store_id=store_id,
            bucket=self._cfg.bucket,
            filename=doc.filename,
        )
