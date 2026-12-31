import json
from unittest.mock import AsyncMock, patch

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from openg2p_connector_service.models import (
    Base,
    ConnectorDefinition,
    DeadLetterEntry,
    RunStatus,
)
from openg2p_connector_service.services.ingestion_service import IngestionService


@pytest_asyncio.fixture()
async def session():
    engine = create_async_engine("sqlite+aiosqlite://")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    async with async_sessionmaker(engine, expire_on_commit=False)() as s:
        yield s
    await engine.dispose()


def _connector(transport="webhook", **cfg):
    return ConnectorDefinition(
        connector_id="c1",
        name="c1",
        platform="generic",
        transport_type=transport,
        g2p_sender_id="partner",
        g2p_register_mnemonic="Household",
        source_config_json=json.dumps(cfg),
    )


@pytest.mark.asyncio
async def test_unexpected_pull_error_goes_to_dlq_not_raised(session):
    svc = IngestionService()
    conn = _connector(document_pull={"mode": "auto"})
    with patch.object(
        IngestionService, "_pull_documents", AsyncMock(side_effect=httpx.ConnectError("x"))
    ), patch.object(svc._client, "send", AsyncMock(return_value="cid")) as send:
        run = await svc.process_record(conn, "e1", {"a": 1}, session)
    assert run.status == RunStatus.FAILED
    send.assert_not_called()
    dlq = (await session.execute(select(DeadLetterEntry))).scalars().all()
    assert len(dlq) == 1 and dlq[0].error_category == "transient"


@pytest.mark.asyncio
async def test_missing_sender_id_is_config_error(session):
    svc = IngestionService()
    conn = _connector(document_pull={"mode": "auto"})
    conn.g2p_sender_id = None
    with patch.object(svc._client, "send", AsyncMock(return_value="cid")):
        run = await svc.process_record(conn, "e2", {"a": 1}, session)
    assert run.status == RunStatus.FAILED and "g2p_sender_id" in run.last_error
    dlq = (await session.execute(select(DeadLetterEntry))).scalars().all()
    assert dlq[0].error_category == "config"


@pytest.mark.asyncio
async def test_documents_uploaded_through_partner_api_then_referenced(session):
    svc = IngestionService()
    conn = _connector(document_pull={"fields": [{"path": "household_attachment.photo", "label": "Photo"}]})
    photo = "data:image/png;base64,iVBORw0KGgo="
    record = {"household_attachment": {"photo": photo}}
    upload = AsyncMock(return_value={"document_id": "reg-doc-1"})
    session_factory = async_sessionmaker(session.bind, expire_on_commit=False)
    with patch(
        "openg2p_connector_service.services.ingestion_service.get_session_factory",
        return_value=session_factory,
    ), patch.object(svc._document_client, "upload", upload), patch.object(
        svc._client, "send", AsyncMock(return_value="cid")
    ) as send:
        first = await svc.process_record(conn, "e3", record, session)
        retry = await svc._pull_documents(conn, record, {"household_attachment": {"photo": photo}}, "e3")

    assert first.status == RunStatus.SUCCESS, first.last_error
    outbound = send.call_args.kwargs["payload"]
    assert outbound["message"]["payload"]["household_attachment"]["photo"] == {
        "document_id": "reg-doc-1",
        "label": "Photo",
    }
    assert upload.await_count == 1
    assert upload.await_args.kwargs["sender_id"] == "partner"
    assert retry.reused == 1


@pytest.mark.asyncio
async def test_odk_normalize_only_for_odk_connectors(session):
    svc = IngestionService()
    payload = {"location_details": {"locality_ea_code": "X1"}}
    with patch.object(svc._client, "send", AsyncMock(return_value="cid")) as send:
        await svc.process_record(_connector("webhook"), "e3", dict(payload), session)
    sent = send.call_args.kwargs["payload"]["message"]["payload"]
    assert "household_location_details" not in sent


@pytest.mark.asyncio
@pytest.mark.parametrize("cfg, normalized", [({}, False), ({"odk_normalize": True}, True)])
async def test_odk_normalize_is_opt_in(session, cfg, normalized):
    svc = IngestionService()
    payload = {"location_details": {"locality_ea_code": "X1"}}
    with patch.object(svc._client, "send", AsyncMock(return_value="cid")) as send:
        await svc.process_record(_connector("odk_central", **cfg), "e4", dict(payload), session)
    sent = send.call_args.kwargs["payload"]["message"]["payload"]
    assert ("household_location_details" in sent) is normalized
