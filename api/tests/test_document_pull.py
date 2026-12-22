import json

import httpx
import pytest

from openg2p_connector_service.documents import (
    DocumentPullConfig,
    DocumentPullError,
    DocumentPullService,
    FetchedDocument,
)
from openg2p_connector_service.documents.fetchers import ChainedFetcher, HttpUrlFetcher
from openg2p_connector_service.documents.pull import iter_slots, parse_path
from openg2p_connector_service.documents.store import (
    DocumentStore,
    StorageSettings,
    StoredDocument,
    document_ids_for,
)
from openg2p_connector_service.transports.odk_attachments import OdkAttachmentFetcher


class MemoryStore(DocumentStore):
    def __init__(self):
        self.rows: dict[str, StoredDocument] = {}
        self.blobs: dict[str, bytes] = {}

    async def get_existing(self, document_id):
        row = self.rows.get(document_id)
        return StoredDocument(**{**row.__dict__, "reused": True}) if row else None

    async def put(self, stable_key, doc: FetchedDocument):
        document_id, store_id = document_ids_for(stable_key)
        self.blobs[store_id] = doc.content
        row = StoredDocument(document_id, store_id, "documents", doc.filename)
        self.rows[document_id] = row
        return row


def _odk_client(attachments: dict[str, bytes], *, draft_only=False):
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        calls.append(path)
        is_draft = "/draft/" in path
        if draft_only and not is_draft:
            return httpx.Response(404)
        if path.endswith("/attachments"):
            return httpx.Response(
                200, json=[{"name": n, "exists": True} for n in attachments]
            )
        name = path.rsplit("/", 1)[-1]
        if name in attachments:
            return httpx.Response(
                200, content=attachments[name], headers={"content-type": "image/jpeg"}
            )
        return httpx.Response(404)

    return httpx.AsyncClient(transport=httpx.MockTransport(handler)), calls


def _odk_fetcher(client, **kw):
    return OdkAttachmentFetcher(
        base_url="https://odk.test",
        project_id=3,
        form_id="nsr_hh",
        instance_id="uuid:abc",
        headers={"Authorization": "Bearer t"},
        client=client,
        **kw,
    )


def _payload():
    return {
        "__id": "uuid:abc",
        "household_documents": {
            "household_documents_row1": {
                "household_attachment_one": "1700000001.jpg",
                "household_attachment_two": "",
            },
            "household_documents_row2": {"household_attachment_four": "1700000004.jpg"},
        },
        "members": [{"name": "A", "id_photo": "1700000009.jpg"}, {"name": "B"}],
    }


def test_parse_and_iter_slots():
    assert parse_path("a.*.b[*].c[0]") == ["a", "*", "b", "[*]", "c", 0]
    data = _payload()
    hits = list(iter_slots(data, parse_path("household_documents.*.household_attachment_*")))
    assert sorted(k for _, k in hits) == [
        "household_attachment_four",
        "household_attachment_one",
        "household_attachment_two",
    ]
    assert [c[k] for c, k in iter_slots(data, parse_path("members[*].id_photo"))] == [
        "1700000009.jpg"
    ]


def test_config_parsing_and_disabled_without_fields():
    assert not DocumentPullConfig.from_source_config({}).enabled
    assert not DocumentPullConfig.from_source_config({"document_pull": {}}).enabled
    assert DocumentPullConfig.from_source_config({"document_pull": {"mode": "auto"}}).enabled
    cfg = DocumentPullConfig.from_source_config(
        {"document_pull": {"fields": ["a.b", {"path": "c", "label": "Photo"}]}}
    )
    assert cfg.enabled and [f.label for f in cfg.fields] == ["{key}", "Photo"]
    with pytest.raises(ValueError):
        DocumentPullConfig.from_source_config({"document_pull": {"mode": "x"}})


@pytest.mark.asyncio
async def test_fields_mode_replaces_with_document_objects():
    client, _ = _odk_client({"1700000001.jpg": b"one", "1700000004.jpg": b"four"})
    cfg = DocumentPullConfig.from_source_config(
        {
            "document_pull": {
                "fields": [{"path": "household_documents.*.household_attachment_*"}],
                "collect_into": "documents",
            }
        }
    )
    store = MemoryStore()
    payload = _payload()
    result = await DocumentPullService(cfg, _odk_fetcher(client), store).apply(payload)

    row1 = payload["household_documents"]["household_documents_row1"]
    assert row1["household_attachment_one"]["label"] == "household_attachment_one"
    assert row1["household_attachment_two"] == ""  # empty untouched
    assert result.count == 2 and not result.skipped
    assert sorted(store.blobs.values()) == [b"four", b"one"]
    assert {d["document_id"] for d in payload["documents"]} == {
        d["document_id"] for d in result.pulled
    }
    # members not configured -> untouched
    assert payload["members"][0]["id_photo"] == "1700000009.jpg"


@pytest.mark.asyncio
async def test_auto_mode_and_idempotent_ids():
    files = {"1700000001.jpg": b"1", "1700000004.jpg": b"4", "1700000009.jpg": b"9"}
    cfg = DocumentPullConfig.from_source_config(
        {"document_pull": {"mode": "auto", "output": "id"}}
    )
    store = MemoryStore()

    client, calls = _odk_client(files)
    p1 = _payload()
    r1 = await DocumentPullService(cfg, _odk_fetcher(client), store).apply(p1)
    assert r1.count == 3 and r1.reused == 0
    assert isinstance(p1["members"][0]["id_photo"], str)
    assert p1["members"][0]["id_photo"] != "1700000009.jpg"
    assert p1["__id"] == "uuid:abc"  # not an attachment name

    # Replay: same ids, nothing downloaded again.
    client2, calls2 = _odk_client(files)
    p2 = _payload()
    r2 = await DocumentPullService(cfg, _odk_fetcher(client2), store).apply(p2)
    assert r2.reused == 3
    assert p2 == p1
    assert all(c.endswith("/attachments") for c in calls2)


@pytest.mark.asyncio
async def test_draft_form_fallback():
    client, calls = _odk_client({"1700000001.jpg": b"x"}, draft_only=True)
    f = _odk_fetcher(client)
    doc = await f.fetch("1700000001.jpg", max_bytes=1000)
    assert doc.content == b"x" and doc.content_type == "image/jpeg"
    assert any("/draft/submissions/uuid%3Aabc/attachments/" in c or "/draft/" in c for c in calls)


@pytest.mark.asyncio
async def test_on_error_skip_vs_fail_and_size_limit():
    client, _ = _odk_client({"1700000001.jpg": b"x" * 50})
    payload = _payload()
    cfg = DocumentPullConfig.from_source_config(
        {"document_pull": {"fields": ["household_documents.*.*"], "max_bytes": 10}}
    )
    result = await DocumentPullService(cfg, _odk_fetcher(client), MemoryStore()).apply(payload)
    assert result.count == 0 and len(result.skipped) == 2
    assert payload["household_documents"]["household_documents_row1"][
        "household_attachment_one"
    ] == "1700000001.jpg"

    cfg_fail = DocumentPullConfig.from_source_config(
        {"document_pull": {"fields": ["household_documents.*.*"], "on_error": "fail"}}
    )
    client, _ = _odk_client({})
    with pytest.raises(DocumentPullError):
        await DocumentPullService(cfg_fail, _odk_fetcher(client), MemoryStore()).apply(_payload())


@pytest.mark.asyncio
async def test_http_url_fallback_through_chain():
    def handler(request):
        return httpx.Response(200, content=b"pdf", headers={"content-type": "application/pdf"})

    http = HttpUrlFetcher(client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    odk_client, _ = _odk_client({})
    chain = ChainedFetcher(_odk_fetcher(odk_client), http)
    payload = {"doc": "https://files.test/a/b/consent.pdf"}
    cfg = DocumentPullConfig.from_source_config({"document_pull": {"fields": ["doc"]}})
    store = MemoryStore()
    result = await DocumentPullService(cfg, chain, store).apply(payload)
    assert result.count == 1
    assert next(iter(store.rows.values())).filename == "consent.pdf"


def test_storage_settings_resolve():
    class S:
        s3_endpoint = "garage.example.org:443"
        s3_access_key = "k"
        s3_secret_key = "s"
        s3_secure = True
        s3_region = "us-east-1"
        s3_documents_bucket = "documents"
        registry_db_dsn = "postgresql://u:p@db/registry"

    cfg = StorageSettings.resolve({"bucket": "other"}, S())
    assert cfg is not None and cfg.bucket == "other" and cfg.s3_secure is True

    class Empty(S):
        s3_endpoint = ""

    assert StorageSettings.resolve({}, Empty()) is None
    assert json.dumps(document_ids_for("k")) == json.dumps(document_ids_for("k"))
