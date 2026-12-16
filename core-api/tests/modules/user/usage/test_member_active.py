"""member_active: authenticated member calls reach the recorder; non-members do not."""
import uuid
from types import SimpleNamespace

from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient

from app.core import auth, problem, tenancy
from app.core.tenancy import get_tenant_id
from app.modules.user.usage import middleware as usage_middleware
from app.modules.user.usage.middleware import member_activity_middleware
from tests.support import FakeConn, TenantCtx


def test_member_requests_record_member_active_and_non_members_do_not(monkeypatch):
    tenant = uuid.uuid4()
    roles = {tenant: "owner"}

    class Conn(FakeConn):
        async def fetchval(self, sql, sub, tenant_id):
            return roles.get(tenant_id)

    monkeypatch.setattr(tenancy, "verify_token", lambda token: auth.Claims({"sub": "u1"}, token))

    async def get_pool():
        return SimpleNamespace(acquire=lambda: TenantCtx(Conn()))

    monkeypatch.setattr(tenancy, "get_pool", get_pool)
    recorded = []

    async def fake_record(*, tenant_id, principal):
        recorded.append((tenant_id, principal))

    monkeypatch.setattr(usage_middleware, "record_member_active", fake_record)

    app = FastAPI()
    problem.install(app)

    @app.get("/probe")
    async def probe(tenant_id: str = Depends(get_tenant_id)):
        return {"tenant_id": tenant_id}

    app.middleware("http")(member_activity_middleware)
    client = TestClient(app)
    headers = {"Authorization": "Bearer t", "X-Tenant-Id": str(tenant)}
    assert client.get("/probe", headers=headers).status_code == 200
    assert client.get("/probe", headers=headers).status_code == 200
    assert recorded == [(str(tenant), "u1"), (str(tenant), "u1")]

    other = uuid.uuid4()
    r = client.get("/probe", headers={"Authorization": "Bearer t", "X-Tenant-Id": str(other)})
    assert r.status_code == 404
    assert recorded == [(str(tenant), "u1"), (str(tenant), "u1")]
