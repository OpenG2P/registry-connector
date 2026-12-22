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

Works for every transport. What a value can be:
  * an inline ``data:<type>;base64,...`` URI, or raw base64 on a field with
    ``"encoding": "base64"``;
  * an ``http(s)`` URL on a host listed in ``http.allowed_hosts``;
  * a bare id / filename on a field with ``"url_template"``
    (``https://dms.example.org/files/{value}``; host auto-allowed);
  * a source attachment name the transport can fetch (ODK Central today).

``mode``:
  * ``fields`` - only the listed ``fields`` paths are pulled.
  * ``auto`` - also pulls, anywhere in the payload, every data URI, every URL
    on an allowed host, and every value equal to an attachment name the
    transport lists (ODK: ``GET .../submissions/{id}/attachments``).

Per-field options: ``label``, ``url_template``, ``encoding`` (``base64``),
``filename`` (template, e.g. ``"{key}.jpg"``) and ``content_type``.

``http``: ``allowed_hosts`` (host globs, ``*`` = any), ``headers`` (sent only
to allowed hosts), ``use_connector_auth`` (send the connector's auth headers
to allowed hosts), ``verify_tls`` (default true).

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
fails the run so it lands in the DLQ and can be replayed. Either way a
document-store failure, or a source that says the file is not uploaded yet,
fails the run (transient) so nothing is silently lost.

``storage``: only ``bucket`` and ``created_by`` may be overridden here;
credentials and the registry DSN come from service settings, never from
connector config.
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


def _as_int(value: Any, default: int, name: str) -> int:
    if value in (None, ""):
        return default
    try:
        number = int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"document_pull.{name} must be an integer") from exc
    if number <= 0:
        raise ValueError(f"document_pull.{name} must be positive")
    return number


@dataclass(frozen=True)
class DocumentFieldSpec:
    path: str
    label: str = "{key}"
    url_template: str | None = None
    encoding: str | None = None
    filename: str | None = None
    content_type: str | None = None


@dataclass
class HttpFetchConfig:
    allowed_hosts: list[str] = field(default_factory=list)
    headers: dict[str, str] = field(default_factory=dict)
    use_connector_auth: bool = False
    verify_tls: bool = True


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
    http: HttpFetchConfig = field(default_factory=HttpFetchConfig)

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
                encoding = (str(item.get("encoding") or "").strip().lower()) or None
                if encoding not in (None, "base64"):
                    raise ValueError(
                        f"document_pull field encoding must be 'base64', got {encoding!r}"
                    )
                url_template = str(item.get("url_template") or "").strip() or None
                if url_template and "{value}" not in url_template:
                    raise ValueError("document_pull url_template must contain {value}")
                fields.append(
                    DocumentFieldSpec(
                        path=str(item["path"]).strip(),
                        label=str(item.get("label") or "{key}"),
                        url_template=url_template,
                        encoding=encoding,
                        filename=str(item.get("filename") or "").strip() or None,
                        content_type=str(item.get("content_type") or "").strip() or None,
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
        http_raw = raw.get("http") if isinstance(raw.get("http"), dict) else {}
        hosts = http_raw.get("allowed_hosts") or []
        if isinstance(hosts, str):
            hosts = [h.strip() for h in hosts.split(",")]
        headers = http_raw.get("headers") if isinstance(http_raw.get("headers"), dict) else {}
        http = HttpFetchConfig(
            allowed_hosts=[str(h).strip() for h in hosts if str(h).strip()],
            headers={str(k): str(v) for k, v in headers.items()},
            use_connector_auth=_as_bool(http_raw.get("use_connector_auth")),
            verify_tls=_as_bool(http_raw.get("verify_tls"), default=True),
        )
        return cls(
            enabled=enabled,
            mode=mode,
            fields=fields,
            output=output,
            collect_into=(str(raw["collect_into"]).strip() or None)
            if raw.get("collect_into")
            else None,
            on_error=on_error,
            max_bytes=_as_int(raw.get("max_bytes"), cls.max_bytes, "max_bytes"),
            storage=dict(storage),
            http=http,
        )

    def template_hosts(self) -> list[str]:
        """Hosts named by url_template fields (allowed implicitly)."""
        from urllib.parse import urlparse

        hosts = []
        for spec in self.fields:
            if spec.url_template:
                host = urlparse(spec.url_template.replace("{value}", "x")).hostname
                if host:
                    hosts.append(host)
        return hosts
