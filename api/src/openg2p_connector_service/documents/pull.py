"""Walk a payload, pull referenced documents and swap in registry document ids."""

from __future__ import annotations

import fnmatch
import logging
import re
from dataclasses import dataclass, field
from typing import Any, Iterator
from urllib.parse import quote

from .config import DocumentFieldSpec, DocumentPullConfig
import httpx

from .fetchers import DocumentFetcher, DocumentNotAllowed, DocumentPending, DocumentTooLarge
from .store import DocumentStore, StoredDocument

_logger = logging.getLogger("connector.documents.pull")

_SEGMENT = re.compile(r"([^.\[\]]+)|\[(\*|\d+)\]")


class DocumentPullError(RuntimeError):
    """Fails the run. ``category`` feeds DLQ triage: ``transient`` (retry /
    replay can succeed) or ``permanent``."""

    def __init__(self, message: str, category: str = "transient"):
        super().__init__(message)
        self.category = category


def classify_error(exc: BaseException) -> str:
    if isinstance(exc, DocumentPending):
        return "transient"
    if isinstance(exc, (DocumentTooLarge, DocumentNotAllowed, FileNotFoundError)):
        return "permanent"
    if isinstance(exc, httpx.HTTPStatusError):
        code = exc.response.status_code
        return "permanent" if 400 <= code < 500 and code not in (408, 425, 429) else "transient"
    if isinstance(exc, ValueError):  # malformed data URI / base64
        return "permanent"
    return "transient"


_REGISTRY_VALIDATION_CODES = ("DOC-VAL-", "REQ-VAL-")


def _upload_error_category(exc: BaseException) -> str:
    """The registry rejecting the file itself will not change on retry."""
    error_code = str(getattr(exc, "error_code", "") or "")
    if error_code.startswith(_REGISTRY_VALIDATION_CODES):
        return "permanent"
    if isinstance(exc, httpx.HTTPStatusError):
        return classify_error(exc)
    return "transient"


@dataclass
class DocumentPullResult:
    pulled: list[dict[str, Any]] = field(default_factory=list)
    reused: int = 0
    skipped: list[dict[str, str]] = field(default_factory=list)

    @property
    def count(self) -> int:
        return len(self.pulled)


@dataclass
class _Slot:
    container: dict | list
    key: str | int
    label: str
    spec: DocumentFieldSpec | None = None


def parse_path(path: str) -> list[str | int]:
    """``a.*.b[*].c[0]`` -> ``['a', '*', 'b', '[*]', 'c', 0]``."""
    out: list[str | int] = []
    pos = 0
    for m in _SEGMENT.finditer(path):
        gap = path[pos:m.start()]
        if gap not in ("", "."):
            raise ValueError(f"invalid document path {path!r} near {gap!r}")
        pos = m.end()
    if path[pos:] not in ("",):
        raise ValueError(f"invalid document path {path!r}")
    for name, index in _SEGMENT.findall(path):
        if name:
            out.append(name)
        elif index == "*":
            out.append("[*]")
        else:
            out.append(int(index))
    if not out:
        raise ValueError(f"empty document path {path!r}")
    return out


def iter_slots(data: Any, segments: list[str | int]) -> Iterator[tuple[dict | list, str | int]]:
    """Yield ``(container, key)`` for every leaf the path matches."""
    if not segments:
        return
    head, rest = segments[0], segments[1:]
    candidates: list[tuple[dict | list, str | int]] = []
    if head == "[*]":
        if isinstance(data, list):
            candidates = [(data, i) for i in range(len(data))]
    elif isinstance(head, int):
        if isinstance(data, list) and -len(data) <= head < len(data):
            candidates = [(data, head)]
    elif isinstance(data, dict):
        if any(ch in head for ch in "*?["):
            candidates = [(data, k) for k in list(data) if fnmatch.fnmatchcase(str(k), head)]
        elif head in data:
            candidates = [(data, head)]
    for container, key in candidates:
        if rest:
            yield from iter_slots(container[key], rest)
        else:
            yield container, key


def _iter_all_strings(data: Any) -> Iterator[tuple[dict | list, str | int]]:
    if isinstance(data, dict):
        for k, v in list(data.items()):
            if isinstance(v, str):
                yield data, k
            else:
                yield from _iter_all_strings(v)
    elif isinstance(data, list):
        for i, v in enumerate(data):
            if isinstance(v, str):
                yield data, i
            else:
                yield from _iter_all_strings(v)


def _label_for(template: str, key: str | int, filename: str) -> str:
    try:
        return template.format(key=key, filename=filename)
    except (KeyError, IndexError, ValueError):
        return template


def _shorten(value: str, limit: int = 120) -> str:
    """Keep logs/DLQ free of whole base64 blobs."""
    if value.startswith("data:"):
        return value.split(",", 1)[0] + ",..."
    return value if len(value) <= limit else value[:limit] + "..."


def _ensure_list(data: dict, dotted: str) -> list:
    """Return the list at *dotted*, creating missing parts. Never overwrites
    existing data of another type (raises ``ValueError`` instead)."""
    parts = dotted.split(".")
    cur: Any = data
    for part in parts[:-1]:
        nxt = cur.get(part)
        if nxt is None:
            nxt = {}
            cur[part] = nxt
        elif not isinstance(nxt, dict):
            raise ValueError(f"document_pull.collect_into: {part!r} is not an object")
        cur = nxt
    target = cur.get(parts[-1])
    if target is None:
        target = []
        cur[parts[-1]] = target
    elif not isinstance(target, list):
        raise ValueError(f"document_pull.collect_into: {parts[-1]!r} is not a list")
    return target


class DocumentPullService:
    def __init__(
        self,
        config: DocumentPullConfig,
        fetcher: DocumentFetcher,
        store: DocumentStore,
        *,
        scope: str = "",
    ):
        """*scope* (e.g. ``connector_id|source_event_id``) keeps document ids
        per record, so the same file in two records gets two catalog rows
        (the registry deletes catalog rows when a document is removed)."""
        self._cfg = config
        self._fetcher = fetcher
        self._store = store
        self._scope = scope
        self._listing_error: str | None = None

    async def _collect_slots(self, payload: dict) -> list[_Slot]:
        slots: list[_Slot] = []
        seen: set[tuple[int, str | int]] = set()

        def add(container, key, spec: DocumentFieldSpec | None) -> None:
            ident = (id(container), key)
            if ident in seen:
                return
            value = container[key]
            if not isinstance(value, str) or not value.strip():
                return
            seen.add(ident)
            label_tpl = spec.label if spec else "{key}"
            slots.append(
                _Slot(
                    container=container,
                    key=key,
                    label=_label_for(label_tpl, key, value.strip()),
                    spec=spec,
                )
            )

        for spec in self._cfg.fields:
            for container, key in iter_slots(payload, parse_path(spec.path)):
                add(container, key, spec)

        if self._cfg.mode == "auto":
            try:
                names = await self._fetcher.list_references() or set()
            except Exception as exc:
                if self._cfg.on_error == "fail":
                    raise DocumentPullError(
                        f"could not list source attachments: {exc}", classify_error(exc)
                    ) from exc
                _logger.warning("document pull: could not list attachments: %s", exc)
                self._listing_error = str(exc)[:300]
                names = set()
            for container, key in _iter_all_strings(payload):
                value = container[key].strip()
                if value in names or self._fetcher.auto_detect(value):
                    add(container, key, None)
        return slots

    @staticmethod
    def _reference_for(slot: _Slot, raw: str) -> str:
        spec = slot.spec
        if spec and spec.encoding == "base64" and not raw.startswith("data:"):
            ctype = spec.content_type or "application/octet-stream"
            return f"data:{ctype};base64,{raw}"
        if spec and spec.url_template:
            return spec.url_template.replace("{value}", quote(raw, safe=""))
        return raw

    async def _existing(self, stable_key: str) -> StoredDocument | None:
        try:
            return await self._store.get_existing(stable_key)
        except Exception as exc:
            raise DocumentPullError(f"document store unavailable: {exc}") from exc

    async def _put(self, stable_key: str, fetched) -> StoredDocument:
        try:
            return await self._store.put(stable_key, fetched)
        except Exception as exc:
            raise DocumentPullError(
                f"document upload failed: {exc}", category=_upload_error_category(exc)
            ) from exc

    async def _store_one(
        self, reference: str, slot: _Slot, result: DocumentPullResult
    ) -> StoredDocument:
        """Store errors always fail the run (transient); fetch errors raise
        as-is so ``on_error`` can decide."""
        stable_key = f"{self._scope}|{self._fetcher.stable_key(reference)}"
        existing = await self._existing(stable_key)
        if existing is not None:
            result.reused += 1
            return existing
        fetched = await self._fetcher.fetch(reference, max_bytes=self._cfg.max_bytes)
        spec = slot.spec
        if spec and spec.filename:
            fetched.filename = _label_for(spec.filename, slot.key, fetched.filename)
        if spec and spec.content_type:
            fetched.content_type = spec.content_type
        return await self._put(stable_key, fetched)

    async def apply(self, payload: dict[str, Any]) -> DocumentPullResult:
        """Mutate *payload* in place.

        Raises :class:`DocumentPullError` when the document store fails, when
        the source says a document is not uploaded yet, or (``on_error:
        fail``) when any document cannot be fetched. Raises ``ValueError`` on
        configuration conflicts."""
        result = DocumentPullResult()
        if not self._cfg.enabled or not isinstance(payload, dict):
            return result

        slots = await self._collect_slots(payload)
        if self._listing_error:
            result.skipped.append({"reference": "<attachment list>", "reason": self._listing_error})
        cache: dict[str, StoredDocument] = {}
        for slot in slots:
            raw = slot.container[slot.key].strip()
            reference = self._reference_for(slot, raw)
            shown = _shorten(raw)
            if not self._fetcher.can_fetch(reference):
                result.skipped.append({"reference": shown, "reason": "unsupported reference"})
                continue
            try:
                stored = cache.get(reference)
                if stored is None:
                    stored = await self._store_one(reference, slot, result)
                    cache[reference] = stored
            except DocumentPullError:
                raise
            except Exception as exc:
                result.skipped.append({"reference": shown, "reason": str(exc)[:300]})
                _logger.warning("Document pull failed for %r: %s", shown, exc)
                if self._cfg.on_error == "fail" or isinstance(exc, DocumentPending):
                    raise DocumentPullError(
                        f"document pull failed for {shown!r}: {exc}", classify_error(exc)
                    ) from exc
                continue

            entry = {"document_id": stored.document_id, "label": slot.label}
            slot.container[slot.key] = entry if self._cfg.output == "object" else stored.document_id
            result.pulled.append(entry)

        if self._cfg.collect_into and result.pulled:
            target = _ensure_list(payload, self._cfg.collect_into)
            have = {d.get("document_id") for d in target if isinstance(d, dict)}
            target.extend(dict(d) for d in result.pulled if d["document_id"] not in have)
        return result
