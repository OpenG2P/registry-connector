"""Per-connector document pull configuration.

Example ``source_config_json``::

    {
      "document_pull": {
        "enabled": true,
        "mode": "fields",
        "fields": [
          {"path": "household_documents.*.household_attachment_*", "label": "{key}"},
          {"path": "members[*].id_photo", "label": "ID photo"}
        ],
        "output": "object",
        "on_error": "skip",
        "max_bytes": 20971520,
        "storage": {"bucket": "documents"}
      }
    }

``mode``:
  * ``fields`` - only the listed ``fields`` paths are pulled.
  * ``auto`` - the transport lists the record's attachments (ODK Central:
    ``GET .../submissions/{id}/attachments``) and every string value in the
    payload equal to an attachment name is pulled. ``fields`` may still be
    given to set labels for specific paths.

``path`` syntax: dot-separated keys; ``*`` matches any key of a mapping (and
``prefix*`` / ``*suffix`` glob a key); ``[*]`` iterates a list, ``[n]`` picks
one index. Example: ``household_documents.*.household_attachment_*``.

``label``: literal text, or a template using ``{key}`` (the leaf key) and
``{filename}``. Defaults to ``{key}``.

``output``:
  * ``object`` - replace the value with ``{"document_id": ..., "label": ...}``
  * ``id`` - replace the value with the bare ``document_id`` string

``collect_into`` (optional): dotted path of a list that also receives every
``{"document_id", "label"}`` pulled for the record (created when missing).

``on_error``: ``skip`` leaves the original value and continues; ``fail``
fails the run so it lands in the DLQ and can be replayed.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

_TRUE = {"1", "true", "yes", "on"}


def _as_bool(value: Any, default: bool = False) -> bool:
    if value is None:
        return default
    if isinstance(value, str):
        return value.strip().lower() in _TRUE
    return bool(value)


@dataclass(frozen=True)
class DocumentFieldSpec:
    path: str
    label: str = "{key}"


@dataclass
class DocumentPullConfig:
    enabled: bool = False
    mode: str = "fields"
    fields: list[DocumentFieldSpec] = field(default_factory=list)
    output: str = "object"
    collect_into: str | None = None
    on_error: str = "skip"
    max_bytes: int = 20 * 1024 * 1024
    storage: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_source_config(cls, source_config: dict[str, Any] | None) -> "DocumentPullConfig":
        raw = (source_config or {}).get("document_pull")
        if not isinstance(raw, dict):
            return cls(enabled=False)

        fields: list[DocumentFieldSpec] = []
        for item in raw.get("fields") or []:
            if isinstance(item, str) and item.strip():
                fields.append(DocumentFieldSpec(path=item.strip()))
            elif isinstance(item, dict) and str(item.get("path") or "").strip():
                fields.append(
                    DocumentFieldSpec(
                        path=str(item["path"]).strip(),
                        label=str(item.get("label") or "{key}"),
                    )
                )

        mode = str(raw.get("mode") or "fields").strip().lower()
        if mode not in ("fields", "auto"):
            raise ValueError(f"document_pull.mode must be 'fields' or 'auto', got {mode!r}")
        output = str(raw.get("output") or "object").strip().lower()
        if output not in ("object", "id"):
            raise ValueError(f"document_pull.output must be 'object' or 'id', got {output!r}")
        on_error = str(raw.get("on_error") or "skip").strip().lower()
        if on_error not in ("skip", "fail"):
            raise ValueError(f"document_pull.on_error must be 'skip' or 'fail', got {on_error!r}")

        enabled = _as_bool(raw.get("enabled"), default=True)
        if mode == "fields" and not fields:
            enabled = False

        storage = raw.get("storage") if isinstance(raw.get("storage"), dict) else {}
        return cls(
            enabled=enabled,
            mode=mode,
            fields=fields,
            output=output,
            collect_into=(str(raw["collect_into"]).strip() or None)
            if raw.get("collect_into")
            else None,
            on_error=on_error,
            max_bytes=int(raw.get("max_bytes") or cls.max_bytes),
            storage=dict(storage),
        )
