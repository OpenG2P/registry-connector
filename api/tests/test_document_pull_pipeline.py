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
async def test_missing_store_config_is_config_error(session):
    svc = IngestionService()
    conn = _connector(document_pull={"mode": "auto"})
    with patch.object(svc._client, "send", AsyncMock(return_value="cid")):
        run = await svc.process_record(conn, "e2", {"a": 1}, session)
    assert run.status == RunStatus.FAILED and "object store" in run.last_error
    dlq = (await session.execute(select(DeadLetterEntry))).scalars().all()
    assert dlq[0].error_category == "config"


@pytest.mark.asyncio
async def test_odk_normalize_only_for_odk_connectors(session):
    svc = IngestionService()
    payload = {"location_details": {"locality_ea_code": "X1"}}
    with patch.object(svc._client, "send", AsyncMock(return_value="cid")) as send:
        await svc.process_record(_connector("webhook"), "e3", dict(payload), session)
    sent = send.call_args.kwargs["payload"]["message"]["payload"]
    assert "household_location_details" not in sent
