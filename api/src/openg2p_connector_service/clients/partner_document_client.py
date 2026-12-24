import hashlib
import json
import logging
import time
import uuid
from datetime import datetime, timezone
from typing import Any

import httpx

from .. import metrics as connector_metrics
from ..auth.jwt_signing import detached_signature
from ..config import get_settings
from ..documents.fetchers import FetchedDocument

_logger = logging.getLogger("connector.client.partner_documents")


class PartnerDocumentRejected(Exception):
    def __init__(self, error_code: str, message: str):
        super().__init__(f"Partner API rejected document: [{error_code}] {message}")
        self.error_code = error_code


class PartnerDocumentClient:
    """Uploads files to the registry through ``/partner/documents/upload_documents``.

    Multipart: the file as ``files`` plus form fields ``header``, ``message``
    and ``signature``. ``message`` lists the file's filename and sha256, so the
    detached JWS over ``{header, message}`` covers the bytes.
    """

    async def upload(
        self,
        document: FetchedDocument,
        sender_id: str,
        connector_id: str | None = None,
        timeout_seconds: float | int | None = None,
    ) -> dict[str, Any]:
        settings = get_settings()
        url = f"{settings.partner_ingest_base_url.rstrip('/')}/partner/documents/upload_documents"
        form = self._form(document, sender_id)
        content_type = document.content_type or "application/octet-stream"
        files = [("files", (document.filename, document.content, content_type))]
        timeout = float(timeout_seconds or settings.partner_ingest_timeout)

        started_at = time.perf_counter()
        status_label = "error"
        try:
            async with httpx.AsyncClient(timeout=timeout) as client:
                response = await client.post(url, data=form, files=files)
                status_label = f"{response.status_code // 100}xx"
                response.raise_for_status()
                body = response.json()
        finally:
            connector_metrics.partner_duration.labels(
                connector_id=connector_id or "unknown",
            ).observe(time.perf_counter() - started_at)
            connector_metrics.partner_requests_total.labels(
                connector_id=connector_id or "unknown",
                status_class=status_label,
            ).inc()

        if body.get("status") != "SUCCESS":
            raise PartnerDocumentRejected(
                body.get("error_code") or "", body.get("error_message") or "unknown"
            )
        documents = body.get("documents") or []
        if len(documents) != 1 or not documents[0].get("document_id"):
            raise PartnerDocumentRejected("", f"expected one document in response, got {len(documents)}")
        return documents[0]

    @staticmethod
    def _form(document: FetchedDocument, sender_id: str) -> dict[str, str]:
        header = {
            "sender_id": sender_id,
            "message_id": uuid.uuid4().hex,
            "message_ts": datetime.now(timezone.utc).isoformat(),
        }
        entry = {"filename": document.filename, "sha256": hashlib.sha256(document.content).hexdigest()}
        if document.content_type:
            entry["content_type"] = document.content_type
        message = {"documents": [entry]}
        form = {"header": json.dumps(header), "message": json.dumps(message)}
        signature = detached_signature({"header": header, "message": message})
        if signature:
            form["signature"] = signature
        return form
