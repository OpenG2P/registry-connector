"""Document fetchers: turn a reference found in a record into bytes.

A transport can supply its own fetcher (see
``BaseTransport.document_fetcher``); otherwise :class:`HttpUrlFetcher` is used,
which only handles values that are absolute ``http(s)`` URLs.
"""

from __future__ import annotations

import mimetypes
import posixpath
from abc import ABC, abstractmethod
from dataclasses import dataclass
from urllib.parse import urlparse

import httpx


@dataclass
class FetchedDocument:
    content: bytes
    content_type: str
    filename: str


class DocumentTooLarge(ValueError):
    pass


def guess_content_type(filename: str, header_value: str | None = None) -> str:
    if header_value:
        return header_value.split(";")[0].strip() or "application/octet-stream"
    return mimetypes.guess_type(filename)[0] or "application/octet-stream"


async def read_limited(response: httpx.Response, max_bytes: int) -> bytes:
    declared = response.headers.get("content-length")
    if declared and declared.isdigit() and int(declared) > max_bytes:
        raise DocumentTooLarge(f"document is {declared} bytes, limit is {max_bytes}")
    chunks: list[bytes] = []
    total = 0
    async for chunk in response.aiter_bytes():
        total += len(chunk)
        if total > max_bytes:
            raise DocumentTooLarge(f"document exceeds limit of {max_bytes} bytes")
        chunks.append(chunk)
    return b"".join(chunks)


class DocumentFetcher(ABC):
    """Fetch documents referenced by one source record."""

    async def list_references(self) -> set[str] | None:
        """Attachment names known for the record, for ``mode: auto``.

        Return ``None`` when the source cannot enumerate attachments.
        """
        return None

    @abstractmethod
    def can_fetch(self, reference: str) -> bool:
        ...

    @abstractmethod
    def stable_key(self, reference: str) -> str:
        """A key that identifies this document across retries (for idempotent ids)."""

    @abstractmethod
    async def fetch(self, reference: str, *, max_bytes: int) -> FetchedDocument:
        ...

    async def aclose(self) -> None:
        return None


class HttpUrlFetcher(DocumentFetcher):
    """Downloads values that are absolute http(s) URLs."""

    def __init__(
        self,
        *,
        headers: dict[str, str] | None = None,
        timeout: float = 60.0,
        verify: bool = True,
        client: httpx.AsyncClient | None = None,
    ):
        self._headers = dict(headers or {})
        self._owns_client = client is None
        self._client = client or httpx.AsyncClient(timeout=timeout, verify=verify)

    def can_fetch(self, reference: str) -> bool:
        return urlparse(reference).scheme in ("http", "https")

    def stable_key(self, reference: str) -> str:
        return f"url:{reference}"

    async def fetch(self, reference: str, *, max_bytes: int) -> FetchedDocument:
        async with self._client.stream("GET", reference, headers=self._headers) as resp:
            resp.raise_for_status()
            content = await read_limited(resp, max_bytes)
            filename = posixpath.basename(urlparse(reference).path) or "document"
            return FetchedDocument(
                content=content,
                content_type=guess_content_type(filename, resp.headers.get("content-type")),
                filename=filename,
            )

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()


class ChainedFetcher(DocumentFetcher):
    """Try a transport-specific fetcher first, then fall back to URL download."""

    def __init__(self, *fetchers: DocumentFetcher):
        self._fetchers = [f for f in fetchers if f is not None]

    def _pick(self, reference: str) -> DocumentFetcher | None:
        for f in self._fetchers:
            if f.can_fetch(reference):
                return f
        return None

    async def list_references(self) -> set[str] | None:
        found: set[str] | None = None
        for f in self._fetchers:
            refs = await f.list_references()
            if refs is not None:
                found = (found or set()) | refs
        return found

    def can_fetch(self, reference: str) -> bool:
        return self._pick(reference) is not None

    def stable_key(self, reference: str) -> str:
        f = self._pick(reference)
        return f.stable_key(reference) if f else reference

    async def fetch(self, reference: str, *, max_bytes: int) -> FetchedDocument:
        f = self._pick(reference)
        if f is None:
            raise ValueError(f"no fetcher can handle reference {reference!r}")
        return await f.fetch(reference, max_bytes=max_bytes)

    async def aclose(self) -> None:
        for f in self._fetchers:
            await f.aclose()

