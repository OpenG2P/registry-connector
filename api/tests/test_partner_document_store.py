import base64
import hashlib
import json
from email.parser import BytesParser
from email.policy import HTTP

import httpx
import jwt
import pytest
import pytest_asyncio
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from openg2p_connector_service.clients import partner_document_client as client_module
from openg2p_connector_service.clients import PartnerDocumentClient, PartnerDocumentRejected
from openg2p_connector_service.config import get_settings
from openg2p_connector_service.documents import FetchedDocument, PartnerApiDocumentStore
from openg2p_connector_service.models import Base, PulledDocument

PDF = FetchedDocument(content=b"%PDF-1.4", content_type="application/pdf", filename="consent.pdf")


@pytest_asyncio.fixture()
async def session_factory():
    engine = create_async_engine("sqlite+aiosqlite://")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


class RecordingClient:
    def __init__(self):
        self.calls = []

    async def upload(self, document, sender_id, connector_id=None, timeout_seconds=None):
        self.calls.append((document, sender_id, connector_id))
        return {"document_id": f"reg-doc-{len(self.calls)}"}


@pytest.mark.asyncio
async def test_store_uploads_once_and_reuses_by_stable_key(session_factory):
    client = RecordingClient()
    store = PartnerApiDocumentStore(
        connector_id="c1", sender_id="coop-1", client=client, session_factory=session_factory
    )

    assert await store.get_existing("c1|e1|odk:consent.pdf") is None
    stored = await store.put("c1|e1|odk:consent.pdf", PDF)
    reused = await store.get_existing("c1|e1|odk:consent.pdf")

    assert stored.document_id == "reg-doc-1" and not stored.reused
    assert reused.document_id == "reg-doc-1" and reused.reused
    assert client.calls == [(PDF, "coop-1", "c1")]
    async with session_factory() as session:
        rows = (await session.execute(select(PulledDocument))).scalars().all()
    assert [(r.connector_id, r.document_id, r.filename) for r in rows] == [
        ("c1", "reg-doc-1", "consent.pdf")
    ]


@pytest.mark.asyncio
async def test_store_records_nothing_when_upload_fails(session_factory):
    class FailingClient:
        async def upload(self, *args, **kwargs):
            raise PartnerDocumentRejected("FILE_TOO_LARGE", "too big")

    store = PartnerApiDocumentStore(
        connector_id="c1", sender_id="coop-1", client=FailingClient(), session_factory=session_factory
    )

    with pytest.raises(PartnerDocumentRejected):
        await store.put("k", PDF)
    assert await store.get_existing("k") is None


def _mock_partner_api(monkeypatch, response_body):
    requests = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, json=response_body)

    real_client = httpx.AsyncClient
    monkeypatch.setattr(
        client_module.httpx,
        "AsyncClient",
        lambda **kwargs: real_client(transport=httpx.MockTransport(handler), **kwargs),
    )
    monkeypatch.setattr(get_settings(), "partner_ingest_base_url", "http://registry-partner-api/")
    return requests


def _multipart(request):
    """Form fields and files of a multipart request."""
    raw = f"Content-Type: {request.headers['content-type']}\r\n\r\n".encode() + request.content
    fields, files = {}, []
    for part in BytesParser(policy=HTTP).parsebytes(raw).iter_parts():
        name = part.get_param("name", header="content-disposition")
        if part.get_filename():
            files.append((name, part.get_filename(), part.get_content_type(), part.get_payload(decode=True)))
        else:
            fields[name] = part.get_payload(decode=True).decode()
    return fields, files


@pytest.mark.asyncio
async def test_client_sends_multipart_upload(monkeypatch):
    requests = _mock_partner_api(
        monkeypatch, {"status": "SUCCESS", "documents": [{"document_id": "d-1"}]}
    )
    monkeypatch.setattr(get_settings(), "signing_enabled", False)

    uploaded = await PartnerDocumentClient().upload(PDF, sender_id="coop-1", connector_id="c1")

    assert uploaded["document_id"] == "d-1"
    request = requests[0]
    assert str(request.url) == "http://registry-partner-api/partner/documents/upload_documents"
    fields, files = _multipart(request)
    header, message = json.loads(fields["header"]), json.loads(fields["message"])
    assert header["sender_id"] == "coop-1"
    assert header["message_id"] and header["message_ts"]
    assert "signature" not in fields
    assert message["documents"] == [
        {"filename": "consent.pdf", "sha256": hashlib.sha256(PDF.content).hexdigest(),
         "content_type": "application/pdf"}
    ]
    assert files == [("files", "consent.pdf", "application/pdf", PDF.content)]


@pytest.mark.asyncio
async def test_client_signs_header_and_message_when_signing_enabled(monkeypatch):
    requests = _mock_partner_api(
        monkeypatch, {"status": "SUCCESS", "documents": [{"document_id": "d-1"}]}
    )
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    ).decode()
    monkeypatch.setattr(get_settings(), "signing_enabled", True)
    monkeypatch.setattr(get_settings(), "signing_private_key_pem", pem)
    monkeypatch.setattr(get_settings(), "signing_algorithm", "RS256")

    await PartnerDocumentClient().upload(PDF, sender_id="coop-1")

    fields, _ = _multipart(requests[0])
    signed = json.dumps(
        {"header": json.loads(fields["header"]), "message": json.loads(fields["message"])},
        separators=(",", ":"), sort_keys=True, ensure_ascii=False,
    ).encode()
    protected_header, empty, signature = fields["signature"].split(".")
    assert empty == ""
    payload = base64.urlsafe_b64encode(signed).rstrip(b"=").decode()
    jwt.PyJWS().decode(
        f"{protected_header}.{payload}.{signature}", key.public_key(), algorithms=["RS256"]
    )


@pytest.mark.asyncio
async def test_client_raises_on_partner_error(monkeypatch):
    _mock_partner_api(
        monkeypatch,
        {"status": "ERROR", "error_code": "DOC-VAL-003", "error_message": "too big", "documents": []},
    )
    monkeypatch.setattr(get_settings(), "signing_enabled", False)

    with pytest.raises(PartnerDocumentRejected) as raised:
        await PartnerDocumentClient().upload(PDF, sender_id="coop-1")
    assert raised.value.error_code == "DOC-VAL-003"
