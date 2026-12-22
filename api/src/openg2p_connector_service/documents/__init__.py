"""Document pull: fetch binary files referenced by a source record, store them
in the registry document store (S3 / Garage + ``g2p_registry_documents`` catalog) and
replace the reference in the payload with a registry ``document_id``.

The registry ingestion pipeline accepts ``documents: [{document_id, label}]`` on
section rows (ADD -> intake form submission documents, UPDATE -> change-request
documents) but validates every ``document_id`` against the catalog, so the
binary must be uploaded before the payload is sent to Partner API.

Configured per connector under ``source_config_json.document_pull``; see
:class:`DocumentPullConfig`.
"""

from .config import DocumentFieldSpec, DocumentPullConfig
from .fetchers import DocumentFetcher, FetchedDocument, HttpUrlFetcher
from .pull import DocumentPullError, DocumentPullResult, DocumentPullService
from .store import DocumentStore, RegistryDocumentStore, StoredDocument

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
    "RegistryDocumentStore",
    "StoredDocument",
]
