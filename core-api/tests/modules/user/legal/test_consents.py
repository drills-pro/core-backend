import asyncio
from datetime import datetime, timezone
from http import HTTPStatus
import uuid

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.exceptions import HTTPException

from app.core import problem
from app.modules.user.legal import ConsentAccept, LegalDocument, routes, service
from app.modules.user.legal.constants import ConsentSource, LegalDocumentKind
from tests.support import FakeConn

DOCS = [
    {"id": uuid.uuid4(), "kind": "terms", "version": "2026-12-16", "effective_at": datetime.now(timezone.utc), "url": "/legal/terms", "sha256": None},
    {"id": uuid.uuid4(), "kind": "privacy", "version": "2026-12-16", "effective_at": datetime.now(timezone.utc), "url": "/legal/privacy", "sha256": None},
]
ACCEPTS = [ConsentAccept(kind=kind, version="2026-12-16") for kind in LegalDocumentKind]


def test_accepting_current_versions_appends_rows_and_requires_all_for_tenant_creation():
    conn = FakeConn(rowset=[dict(d) for d in DOCS])
    assert asyncio.run(service.record_consents(conn, uuid.uuid4(), "u1", ACCEPTS[:1], ConsentSource.TENANT_CREATION)) == 1
    assert len(conn.executed) == 1

    conn = FakeConn(rowset=[dict(d) for d in DOCS])
    with pytest.raises(HTTPException) as e:
        asyncio.run(service.record_consents(conn, uuid.uuid4(), "u1", ACCEPTS[:1], ConsentSource.TENANT_CREATION, require_all=True))
    assert e.value.status_code == HTTPStatus.PRECONDITION_REQUIRED and not conn.executed


def test_accepting_a_stale_version_is_refused():
    conn = FakeConn(rowset=[dict(d) for d in DOCS])
    stale = [ConsentAccept(kind="terms", version="old")]
    with pytest.raises(HTTPException) as e:
        asyncio.run(service.record_consents(conn, uuid.uuid4(), "u1", stale, ConsentSource.RECONSENT))
    assert e.value.status_code == HTTPStatus.CONFLICT and not conn.executed


def test_legal_routes_list_documents_and_post_consents(monkeypatch):
    async def docs():
        return [LegalDocument(**d) for d in DOCS]

    async def accept(tenant_id, actor, accepts):
        accept.called = (tenant_id, actor, accepts)

    monkeypatch.setattr(service, "list_current", docs)
    monkeypatch.setattr(service, "accept", accept)
    app = FastAPI()
    problem.install(app)
    app.include_router(routes.router)
    app.dependency_overrides[routes.get_tenant_id] = lambda: "t1"
    app.dependency_overrides[routes.get_actor] = lambda: "u1"
    client = TestClient(app)
    assert [d["kind"] for d in client.get("/v1/legal/documents").json()] == ["terms", "privacy"]
    res = client.post("/v1/consents", json={"documents": [{"kind": "terms", "version": "2026-12-16"}]})
    assert res.status_code == 204
    assert accept.called[0] == "t1" and accept.called[1] == "u1"
