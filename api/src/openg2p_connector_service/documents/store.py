"""Where pulled documents go: the registry, through its Partner API.

``PartnerApiDocumentStore`` uploads each file to ``/partner/documents/upload_documents``
and records the returned ``document_id`` against the document's stable key in the
connector database, so a retried or replayed record reuses the upload.
"""

from __future__ import annotations

import hashlib
import logging
from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Any, Callable

from .fetchers import FetchedDocument

_logger = logging.getLogger("connector.documents.store")


def source_key_sha256(stable_key: str) -> str:
    return hashlib.sha256(stable_key.encode("utf-8")).hexdigest()


@dataclass
class StoredDocument:
    document_id: str
    filename: str
    reused: bool = False


class DocumentStore(ABC):
    @abstractmethod
    async def get_existing(self, stable_key: str) -> StoredDocument | None:
        ...

    @abstractmethod
    async def put(self, stable_key: str, doc: FetchedDocument) -> StoredDocument:
        ...


class PartnerApiDocumentStore(DocumentStore):
    def __init__(
        self,
        *,
        connector_id: str,
        sender_id: str,
        client: Any,
        session_factory: Callable[[], Any],
        timeout_seconds: float | None = None,
    ):
        self._connector_id = connector_id
        self._sender_id = sender_id
        self._client = client
        self._session_factory = session_factory
        self._timeout_seconds = timeout_seconds

    async def get_existing(self, stable_key: str) -> StoredDocument | None:
        from ..models import PulledDocument

        async with self._session_factory() as session:
            row = await session.get(PulledDocument, source_key_sha256(stable_key))
        if row is None:
            return None
        return StoredDocument(document_id=row.document_id, filename=row.filename, reused=True)

    async def put(self, stable_key: str, doc: FetchedDocument) -> StoredDocument:
        from ..models import PulledDocument

        uploaded = await self._client.upload(
            doc,
            sender_id=self._sender_id,
            connector_id=self._connector_id,
            timeout_seconds=self._timeout_seconds,
        )
        document_id = str(uploaded["document_id"])
        async with self._session_factory() as session:
            await session.merge(
                PulledDocument(
                    source_key_sha256=source_key_sha256(stable_key),
                    connector_id=self._connector_id,
                    document_id=document_id,
                    filename=doc.filename[:512],
                )
            )
            await session.commit()
        _logger.info(
            "Uploaded document %s (%s, %d bytes) as document_id=%s",
            doc.filename,
            doc.content_type,
            len(doc.content),
            document_id,
        )
        return StoredDocument(document_id=document_id, filename=doc.filename)
