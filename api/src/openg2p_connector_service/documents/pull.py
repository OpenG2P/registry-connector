"""Walk a payload, pull referenced documents and swap in registry document ids."""

from __future__ import annotations

import fnmatch
import logging
import re
from dataclasses import dataclass, field
from typing import Any, Iterator

from .config import DocumentFieldSpec, DocumentPullConfig
from .fetchers import DocumentFetcher
from .store import DocumentStore, StoredDocument, document_ids_for

_logger = logging.getLogger("connector.documents.pull")

_SEGMENT = re.compile(r"([^.\[\]]+)|\[(\*|\d+)\]")


class DocumentPullError(RuntimeError):
    pass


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


def parse_path(path: str) -> list[str | int]:
    """``a.*.b[*].c[0]`` -> ``['a', '*', 'b', '[*]', 'c', 0]``."""
    out: list[str | int] = []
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


def _ensure_list(data: dict, dotted: str) -> list:
    parts = dotted.split(".")
    cur: Any = data
    for part in parts[:-1]:
        nxt = cur.get(part)
        if not isinstance(nxt, dict):
            nxt = {}
            cur[part] = nxt
        cur = nxt
    target = cur.get(parts[-1])
    if not isinstance(target, list):
        target = []
        cur[parts[-1]] = target
    return target


class DocumentPullService:
    def __init__(self, config: DocumentPullConfig, fetcher: DocumentFetcher, store: DocumentStore):
        self._cfg = config
        self._fetcher = fetcher
        self._store = store

    async def _collect_slots(self, payload: dict) -> list[_Slot]:
        slots: list[_Slot] = []
        seen: set[tuple[int, str | int]] = set()

        def add(container: dict | list, key: str | int, label_tpl: str) -> None:
            ident = (id(container), key)
            if ident in seen:
                return
            value = container[key]
            if not isinstance(value, str) or not value.strip():
                return
            seen.add(ident)
            slots.append(
                _Slot(container=container, key=key, label=_label_for(label_tpl, key, value.strip()))
            )

        for spec in self._cfg.fields:
            for container, key in iter_slots(payload, parse_path(spec.path)):
                add(container, key, spec.label)

        if self._cfg.mode == "auto":
            names = await self._fetcher.list_references()
            if names is None:
                _logger.warning("document_pull mode=auto but the source cannot list attachments")
            elif names:
                for container, key in _iter_all_strings(payload):
                    if container[key].strip() in names:
                        add(container, key, DocumentFieldSpec(path="").label)
        return slots

    async def _store_one(self, reference: str, result: DocumentPullResult) -> StoredDocument:
        stable_key = self._fetcher.stable_key(reference)
        document_id, _ = document_ids_for(stable_key)
        existing = await self._store.get_existing(document_id)
        if existing is not None:
            result.reused += 1
            return existing
        fetched = await self._fetcher.fetch(reference, max_bytes=self._cfg.max_bytes)
        return await self._store.put(stable_key, fetched)

    async def apply(self, payload: dict[str, Any]) -> DocumentPullResult:
        """Mutate *payload* in place. Raises :class:`DocumentPullError` when
        ``on_error`` is ``fail`` and any document cannot be pulled."""
        result = DocumentPullResult()
        if not self._cfg.enabled or not isinstance(payload, dict):
            return result

        slots = await self._collect_slots(payload)
        cache: dict[str, StoredDocument] = {}
        for slot in slots:
            reference = slot.container[slot.key].strip()
            if not self._fetcher.can_fetch(reference):
                result.skipped.append({"reference": reference, "reason": "unsupported reference"})
                continue
            try:
                stored = cache.get(reference)
                if stored is None:
                    stored = await self._store_one(reference, result)
                    cache[reference] = stored
            except Exception as exc:
                result.skipped.append({"reference": reference, "reason": str(exc)[:300]})
                _logger.warning("Document pull failed for %r: %s", reference, exc)
                if self._cfg.on_error == "fail":
                    raise DocumentPullError(
                        f"document pull failed for {reference!r}: {exc}"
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
