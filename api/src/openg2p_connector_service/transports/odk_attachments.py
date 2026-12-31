"""ODK Central submission attachment fetcher for document pull."""

from __future__ import annotations

import re
from typing import Any
from urllib.parse import quote as _quote

import httpx

from ..documents.fetchers import (
    DocumentFetcher,
    DocumentPending,
    FetchedDocument,
    guess_content_type,
    read_limited,
)


_FILENAME = re.compile(r"^[^/\\:]+\.[A-Za-z][A-Za-z0-9]{0,7}$")


class OdkAttachmentFetcher(DocumentFetcher):
    """Downloads ODK Central submission attachments by filename.

    ODK stores a file question's value as the bare attachment filename; the
    binary lives at ``.../submissions/{instanceId}/attachments/{filename}``
    (``.../draft/submissions/...`` for draft forms).
    """

    def __init__(
        self,
        *,
        base_url: str,
        project_id: Any,
        form_id: str,
        instance_id: str,
        headers: dict[str, str],
        use_draft: bool = False,
        timeout: float = 60.0,
        client: httpx.AsyncClient | None = None,
    ):
        self._base = base_url.rstrip("/")
        self._project_id = project_id
        self._form_id = form_id
        self._instance_id = instance_id
        self._headers = dict(headers)
        self._use_draft = use_draft
        self._owns_client = client is None
        self._client = client or httpx.AsyncClient(timeout=timeout)
        self._names: set[str] | None = None
        self._pending: set[str] = set()

    def _submission_url(self, *, draft: bool) -> str:
        form = f"{self._base}/v1/projects/{self._project_id}/forms/{_quote(self._form_id, safe='')}"
        if draft:
            form += "/draft"
        return f"{form}/submissions/{_quote(self._instance_id, safe='')}"

    def _draft_order(self) -> tuple[bool, ...]:
        return (True, False) if self._use_draft else (False, True)

    async def list_references(self) -> set[str] | None:
        if self._names is not None:
            return self._names
        for draft in self._draft_order():
            resp = await self._client.get(
                f"{self._submission_url(draft=draft)}/attachments", headers=self._headers
            )
            if resp.status_code == 404:
                continue
            resp.raise_for_status()
            items = [a for a in resp.json() if isinstance(a, dict) and a.get("name")]
            self._names = {str(a["name"]) for a in items}
            self._pending = {str(a["name"]) for a in items if a.get("exists") is False}
            return self._names
        self._names = set()
        return self._names

    def can_fetch(self, reference: str) -> bool:
        if self._names is not None and reference in self._names:
            return True
        # A bare filename with an extension (no scheme / path).
        return bool(_FILENAME.match(reference))

    def stable_key(self, reference: str) -> str:
        return (
            f"odk:{self._base}:{self._project_id}:{self._form_id}:"
            f"{self._instance_id}:{reference}"
        )

    async def fetch(self, reference: str, *, max_bytes: int) -> FetchedDocument:
        last_exc: Exception | None = None
        for draft in self._draft_order():
            url = f"{self._submission_url(draft=draft)}/attachments/{_quote(reference, safe='')}"
            async with self._client.stream("GET", url, headers=self._headers) as resp:
                if resp.status_code == 404:
                    last_exc = FileNotFoundError(f"ODK attachment not found: {reference}")
                    continue
                resp.raise_for_status()
                content = await read_limited(resp, max_bytes)
                return FetchedDocument(
                    content=content,
                    content_type=guess_content_type(reference, resp.headers.get("content-type")),
                    filename=reference,
                )
        # 404 everywhere: if ODK lists it as not yet uploaded, retry later.
        try:
            await self.list_references()
        except httpx.HTTPError:
            pass
        if reference in self._pending:
            raise DocumentPending(f"ODK attachment {reference} not uploaded yet")
        raise last_exc or FileNotFoundError(reference)

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()
