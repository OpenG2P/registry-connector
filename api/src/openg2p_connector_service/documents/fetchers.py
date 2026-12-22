"""Document fetchers: turn a reference found in a record into bytes.

Source-agnostic fetchers work for every transport (webhook, websub, kafka,
ODK...):

* :class:`DataUriFetcher` - inline ``data:<type>;base64,<data>`` values (and
  fields configured with ``encoding: base64``).
* :class:`HttpUrlFetcher` - ``http(s)`` URLs, restricted to ``allowed_hosts``.
  Fields with a ``url_template`` turn a bare id / filename into such a URL.

A transport can add its own fetcher (``BaseTransport.document_fetcher``), e.g.
ODK Central submission attachments.
"""

from __future__ import annotations

import base64
import binascii
import fnmatch
import hashlib
import mimetypes
import posixpath
import re
from abc import ABC, abstractmethod
from dataclasses import dataclass
from urllib.parse import unquote, urlparse

import httpx


@dataclass
class FetchedDocument:
    content: bytes
    content_type: str
    filename: str


class DocumentTooLarge(ValueError):
    """Permanent: retrying will not help."""


class DocumentNotAllowed(ValueError):
    """Permanent: the reference is refused by configuration."""


class DocumentPending(RuntimeError):
    """Transient: the source knows the document but has not received it yet
    (e.g. ODK attachment with ``exists: false``). Always fails the run so it
    is retried, whatever ``on_error`` says."""


def guess_content_type(filename: str, header_value: str | None = None) -> str:
    if header_value:
        value = header_value.split(";")[0].strip()
        if value and value != "application/octet-stream":
            return value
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
        """Attachment names the source knows for the record, for ``mode: auto``.

        Return ``None`` when the source cannot enumerate attachments.
        """
        return None

    def auto_detect(self, reference: str) -> bool:
        """In ``mode: auto``, whether a payload value is unambiguously a
        document reference this fetcher handles (without listing)."""
        return False

    @abstractmethod
    def can_fetch(self, reference: str) -> bool:
        ...

    @abstractmethod
    def stable_key(self, reference: str) -> str:
        """Identifies the document across retries (feeds the idempotent id)."""

    @abstractmethod
    async def fetch(self, reference: str, *, max_bytes: int) -> FetchedDocument:
        ...

    async def aclose(self) -> None:
        return None


_DATA_URI = re.compile(r"^data:([\w.+-]+/[\w.+-]+)?((?:;[\w-]+=[^;,]*)*);base64,(.*)$", re.S)


class DataUriFetcher(DocumentFetcher):
    """Decodes inline ``data:[<type>][;name=<file>];base64,<data>`` values."""

    def can_fetch(self, reference: str) -> bool:
        return reference.startswith("data:") and ";base64," in reference[:256]

    def auto_detect(self, reference: str) -> bool:
        return self.can_fetch(reference)

    def stable_key(self, reference: str) -> str:
        return "data:sha256:" + hashlib.sha256(reference.encode("utf-8")).hexdigest()

    async def fetch(self, reference: str, *, max_bytes: int) -> FetchedDocument:
        match = _DATA_URI.match(reference)
        if not match:
            raise ValueError("malformed data URI")
        content_type, params, payload = match.groups()
        # Base64 is ~4/3 of the decoded size; reject early before decoding.
        if len(payload) * 3 // 4 > max_bytes + 3:
            raise DocumentTooLarge(f"document exceeds limit of {max_bytes} bytes")
        try:
            content = base64.b64decode(re.sub(r"\s+", "", payload), validate=True)
        except (binascii.Error, ValueError) as exc:
            raise ValueError(f"invalid base64 data: {exc}") from exc
        if len(content) > max_bytes:
            raise DocumentTooLarge(f"document exceeds limit of {max_bytes} bytes")
        filename = "document"
        for part in (params or "").split(";"):
            key, _, value = part.partition("=")
            if key.strip().lower() in ("name", "filename") and value:
                filename = posixpath.basename(unquote(value)) or filename
        content_type = content_type or "application/octet-stream"
        if filename == "document":
            ext = mimetypes.guess_extension(content_type) or ""
            filename += ext
        return FetchedDocument(content=content, content_type=content_type, filename=filename)


def _host_allowed(host: str, patterns: list[str]) -> bool:
    host = (host or "").lower()
    return any(fnmatch.fnmatchcase(host, p.lower()) for p in patterns)


class HttpUrlFetcher(DocumentFetcher):
    """Downloads ``http(s)`` URLs whose host matches ``allowed_hosts``.

    ``allowed_hosts`` holds host globs (``files.example.org``,
    ``*.example.org``, ``*`` for any). URLs from untrusted payloads to other
    hosts are refused (SSRF guard). Redirects are followed (up to
    ``max_redirects``) only to allowed hosts; ``headers`` (e.g. a bearer token)
    are sent only on the first hop's host, never across hosts.
    """

    max_redirects = 5

    def __init__(
        self,
        *,
        allowed_hosts: list[str] | None = None,
        headers: dict[str, str] | None = None,
        timeout: float = 60.0,
        verify: bool = True,
        client: httpx.AsyncClient | None = None,
    ):
        self._allowed = [h for h in (allowed_hosts or []) if h]
        self._headers = dict(headers or {})
        self._timeout = timeout
        self._verify = verify
        self._owns_client = client is None
        self._client = client

    def _get_client(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(
                timeout=self._timeout, verify=self._verify, follow_redirects=False
            )
        return self._client

    def can_fetch(self, reference: str) -> bool:
        return urlparse(reference).scheme in ("http", "https")

    def auto_detect(self, reference: str) -> bool:
        parsed = urlparse(reference)
        return (
            parsed.scheme in ("http", "https")
            and bool(self._allowed)
            and _host_allowed(parsed.hostname or "", self._allowed)
        )

    def stable_key(self, reference: str) -> str:
        return f"url:{reference}"

    def _check(self, url: str) -> str:
        host = urlparse(url).hostname or ""
        if urlparse(url).scheme not in ("http", "https"):
            raise DocumentNotAllowed(f"unsupported URL scheme in {url[:60]!r}")
        if not self._allowed or not _host_allowed(host, self._allowed):
            raise DocumentNotAllowed(
                f"host {host!r} is not in document_pull.http.allowed_hosts"
            )
        return host

    async def fetch(self, reference: str, *, max_bytes: int) -> FetchedDocument:
        url = reference
        first_host = self._check(url)
        for _ in range(self.max_redirects + 1):
            host = self._check(url)
            headers = self._headers if host == first_host else {}
            async with self._get_client().stream("GET", url, headers=headers) as resp:
                if resp.is_redirect:
                    location = resp.headers.get("location")
                    if not location:
                        raise DocumentNotAllowed("redirect without Location")
                    url = str(resp.url.join(location))
                    continue
                resp.raise_for_status()
                content = await read_limited(resp, max_bytes)
                filename = posixpath.basename(unquote(urlparse(reference).path)) or "document"
                return FetchedDocument(
                    content=content,
                    content_type=guess_content_type(filename, resp.headers.get("content-type")),
                    filename=filename,
                )
        raise DocumentNotAllowed(f"more than {self.max_redirects} redirects")

    async def aclose(self) -> None:
        if self._owns_client and self._client is not None:
            await self._client.aclose()


class ChainedFetcher(DocumentFetcher):
    """Use the first fetcher that can handle a reference (transport fetcher
    first, then the generic ones)."""

    def __init__(self, *fetchers: DocumentFetcher | None):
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

    def auto_detect(self, reference: str) -> bool:
        return any(f.auto_detect(reference) for f in self._fetchers)

    def can_fetch(self, reference: str) -> bool:
        return self._pick(reference) is not None

    def stable_key(self, reference: str) -> str:
        f = self._pick(reference)
        return f.stable_key(reference) if f else reference

    async def fetch(self, reference: str, *, max_bytes: int) -> FetchedDocument:
        f = self._pick(reference)
        if f is None:
            raise ValueError("no fetcher can handle this reference")
        return await f.fetch(reference, max_bytes=max_bytes)

    async def aclose(self) -> None:
        for f in self._fetchers:
            await f.aclose()
