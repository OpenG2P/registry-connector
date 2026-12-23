"""Document pull: fetch binary files referenced by a source record, upload them
to the registry through its Partner API (``/partner/documents/upload_documents``)
and replace the reference in the payload with the returned ``document_id``.

The registry ingestion pipeline links ``documents: [{document_id, label}]`` on
section rows (ADD -> intake form section documents, UPDATE -> change-request
row documents) and validates every ``document_id`` against its catalog, so the
file is uploaded before the payload is sent to ``/partner/ingest_data``.

Configured per connector under ``source_config_json.document_pull``; see
:class:`DocumentPullConfig`.
"""

from .config import DocumentFieldSpec, DocumentPullConfig
from .fetchers import DocumentFetcher, FetchedDocument, HttpUrlFetcher
from .pull import DocumentPullError, DocumentPullResult, DocumentPullService
from .store import DocumentStore, PartnerApiDocumentStore, StoredDocument

__all__ = [
    "DocumentFetcher",
    "DocumentFieldSpec",
    "DocumentPullConfig",
    "DocumentPullError",
    "DocumentPullResult",
    "DocumentPullService",
    "DocumentStore",
    "FetchedDocument",
    "HttpUrlFetcher",
    "PartnerApiDocumentStore",
    "StoredDocument",
]
