import asyncio
import re
from datetime import datetime, timezone
import uuid

import asyncpg
import pytest
from starlette.exceptions import HTTPException

from app.core.auth import Claims
from app.core.authz import Action, TenantRole, allowed_actions
from app.core.authz.policy import TENANT_ACTIONS
from app.modules.user.auth import routes, service
from app.modules.user.auth.constants import TENANT_SLUG_CONSTRAINT
from app.modules.user.legal import ConsentAccept
from app.modules.user.tenant_members import routes as member_routes
from app.modules.user.tenant_members import service as member_service
from tests.support import FakeConn, TenantCtx

_TEAM_ROW = {"INSERT INTO teams": {"id": uuid.uuid4(), "name": "Default", "created_at": datetime.now(timezone.utc)}}
_CONSENTS = [ConsentAccept(kind="terms", version="2026-12-16"), ConsentAccept(kind="privacy", version="2026-12-16")]


def test_capabilities_follow_the_role_map():
    cap = {r: set(routes._capabilities(r)) for r in TenantRole}
    owner_only = {Action.TENANT_DELETE.value, Action.TENANT_TRANSFER_OWNERSHIP.value}
    assert cap[TenantRole.OWNER] == {a.value for a in TENANT_ACTIONS}
    assert cap[TenantRole.ADMIN] == cap[TenantRole.OWNER] - owner_only
    assert cap[TenantRole.MEMBER] == {"project.create", "project.list"}
    assert all(set(routes._capabilities(r)) == {a.value for a in allowed_actions(r, None, None, ()) & TENANT_ACTIONS} for r in TenantRole)


class Pool:
    def __init__(self, conn):
        self.conn = conn

    def acquire(self):
        return TenantCtx(self.conn)


def _patch(monkeypatch, conn):
    async def pool():
        return Pool(conn)

    async def allowed(*a):
        return True

    monkeypatch.setattr(service, "get_pool", pool)
    monkeypatch.setattr(routes.rate_limit, "check", allowed)
    monkeypatch.setattr(service, "TenantConn", lambda t: TenantCtx(conn))

    async def no_projects(*a):
        return {}

    async def no_pending(*a):
        return {}

    async def record(*a, **k):
        return 2

    monkeypatch.setattr(service, "project_access", no_projects)
    monkeypatch.setattr(service, "pending_consents", no_pending)
    monkeypatch.setattr(service.legal, "record_consents", record)


def test_project_capabilities_name_what_the_role_may_do_there():
    P = uuid.uuid4()
    private = {"project_id": P, "visibility": "private", "default_access": "read", "roles": []}
    internal = {"project_id": P, "visibility": "internal", "default_access": "read", "roles": []}
    bound = {"project_id": P, "visibility": "private", "default_access": "read", "roles": ["editor"]}
    assert routes._project_capabilities("member", [private]) == []  # private and unbound: not theirs to see
    assert Action.PROJECT_READ.value in {a.value for a in routes._project_capabilities("member", [internal])[0].actions}
    assert Action.DATASET_WRITE.value in {a.value for a in routes._project_capabilities("member", [bound])[0].actions}


def test_me_lists_every_tenant_with_capabilities(monkeypatch):
    T1, T2 = uuid.uuid4(), uuid.uuid4()
    rows = [
        {"id": T1, "name": "A", "slug": "a-team", "role": "owner", "status": "active"},
        {"id": T2, "name": "B", "slug": "b-team", "role": "member", "status": "pending_delete"},
    ]
    _patch(monkeypatch, FakeConn(rowset=rows))
    P = uuid.uuid4()

    async def projects(*a):
        return {T1: [{"project_id": P, "visibility": "internal", "default_access": "read", "roles": []}], T2: []}

    monkeypatch.setattr(service, "project_access", projects)
    out = asyncio.run(routes.me(Claims({"sub": "u", "email": "a@b.co", "email_verified": True})))
    assert [t.id for t in out.tenants] == [T1, T2]
    assert [p.id for p in out.tenants[0].projects] == [P] and out.tenants[1].projects == []
    assert [t.slug for t in out.tenants] == ["a-team", "b-team"]
    assert out.tenants[1].status == "pending_delete"
    assert out.tenants[1].capabilities == ["project.create", "project.list"] and out.email_verified is True


def _create(claims, key="k1"):
    class Req:
        headers, client = {}, None

    return routes.create_tenant(routes.TenantCreate(name="Acme", consents=_CONSENTS), Req(), claims, key)


def test_replay_with_the_same_key_returns_the_first_tenant_and_creates_nothing(monkeypatch):
    T = uuid.uuid4()
    conn = FakeConn(row={"id": T, "new_tenant": T, "name": "Acme", "slug": "acme"})
    _patch(monkeypatch, conn)
    out = asyncio.run(_create(Claims({"sub": "u", "email": "a@b.co", "email_verified": True})))
    assert out.id == T and not conn.executed


def test_first_call_claims_the_key_before_inserting_the_tenant(monkeypatch):
    conn = FakeConn(row=None, rows=_TEAM_ROW, vals={"INSERT INTO tenants": "acme"}, val=None)
    _patch(monkeypatch, conn)
    asyncio.run(_create(Claims({"sub": "u", "email": "a@b.co", "email_verified": True})))
    sqls = [s for s, _ in conn.calls]
    assert next(i for i, s in enumerate(sqls) if "tenant_create_keys (" in s) < next(i for i, s in enumerate(sqls) if "INSERT INTO tenants" in s)


def _create_with(slug, conn, monkeypatch):
    class Req:
        headers, client = {}, None

    _patch(monkeypatch, conn)
    claims = Claims({"sub": "u", "email": "a@b.co", "email_verified": True})
    return asyncio.run(routes.create_tenant(routes.TenantCreate(name="Acme Inc.", slug=slug, consents=_CONSENTS), Req(), claims, "k1"))


def _inserted_slug(conn):
    return next(a[2] for s, a in conn.calls if "INSERT INTO tenants" in s)


def test_slug_is_the_name_when_free_and_the_name_with_a_random_ending_when_taken(monkeypatch):
    async def free(conn, slug):
        return False

    async def taken_base(conn, slug):
        return slug == "acme-inc"

    conn = FakeConn(row=None, rows=_TEAM_ROW, vals={"INSERT INTO tenants": "acme-inc"})
    monkeypatch.setattr(service, "slug_taken", free)
    _create_with(None, conn, monkeypatch)
    assert _inserted_slug(conn) == "acme-inc"

    conn = FakeConn(row=None, rows=_TEAM_ROW, vals={"INSERT INTO tenants": "acme-inc-x7k2q"})
    monkeypatch.setattr(service, "slug_taken", taken_base)
    _create_with(None, conn, monkeypatch)
    assert re.fullmatch(r"acme-inc-[a-z0-9]{5}", _inserted_slug(conn))


def test_a_requested_slug_is_used_as_is(monkeypatch):
    conn = FakeConn(row=None, rows=_TEAM_ROW, vals={"INSERT INTO tenants": "mine"})
    assert _create_with("mine", conn, monkeypatch).slug == "mine" and _inserted_slug(conn) == "mine"
    assert not any("SELECT true" in s for s, _ in conn.calls)


def test_slug_availability_is_one_lookup_and_writes_nothing(monkeypatch):
    conn = FakeConn(row=None, vals={"SELECT true": True})
    _patch(monkeypatch, conn)
    assert asyncio.run(service.slug_available("acme")) is False
    assert len(conn.calls) == 1 and "SELECT true FROM tenants" in conn.calls[0][0]


@pytest.mark.parametrize("slug", ["ab", "x" * 41, "-a-b", "a--b", "has space", "admin", "Upper"])
def test_bad_slugs_are_rejected(slug):
    with pytest.raises(ValueError):
        routes.TenantCreate(name="Acme", slug=slug, consents=_CONSENTS)


def test_a_taken_slug_is_a_409_not_a_retry_hint(monkeypatch):
    class Taken(asyncpg.UniqueViolationError):
        constraint_name = TENANT_SLUG_CONSTRAINT

    class Boom(FakeConn):
        async def fetchval(self, sql, *args):
            if "INSERT INTO tenants" in sql:
                raise Taken()
            return await super().fetchval(sql, *args)

    with pytest.raises(HTTPException) as e:
        _create_with("mine", Boom(row=None), monkeypatch)
    assert (e.value.status_code, e.value.detail) == (409, "slug already taken")


def test_unverified_email_is_refused(monkeypatch):
    _patch(monkeypatch, FakeConn())
    with pytest.raises(HTTPException) as e:
        asyncio.run(_create(Claims({"sub": "u", "email": "a@b.co", "email_verified": False})))
    assert e.value.status_code == 403


def test_accept_invitation_refusals_are_one_404(monkeypatch):
    for claims, row in [(Claims({"sub": "u", "email": "a@b.co", "email_verified": False}), {"tenant_id": uuid.uuid4(), "role": "member"}),
                        (Claims({"sub": "u", "email": "a@b.co", "email_verified": True}), None)]:
        conn = FakeConn(row=row)
        async def pool(conn=conn):
            return Pool(conn)
        monkeypatch.setattr(member_service, "get_pool", pool)
        with pytest.raises(HTTPException) as e:
            asyncio.run(member_routes.accept_invitation("tok", claims))
        assert e.value.status_code == 404


T9 = uuid.uuid4()


def test_accept_invitation_joins_the_invited_tenant(monkeypatch):
    conn = FakeConn(row={"tenant_id": T9, "role": "admin", "joined": True})

    async def pool():
        return Pool(conn)

    monkeypatch.setattr(member_service, "get_pool", pool)
    monkeypatch.setattr(member_service, "TenantConn", lambda t: TenantCtx(conn))
    out = asyncio.run(member_routes.accept_invitation("tok", Claims({"sub": "u", "email": "a@b.co", "email_verified": True})))
    assert out.tenant_id == T9 and out.role == "admin"
    assert "accept_tenant_invitation" in conn.calls[0][0]
    assert len(conn.calls) > 1  # the join is audited


def test_accepting_again_returns_the_workspace_and_audits_nothing(monkeypatch):
    conn = FakeConn(row={"tenant_id": T9, "role": "member", "joined": False})

    async def pool():
        return Pool(conn)

    def no_tenant_conn(_):
        raise AssertionError("a repeated accept changes nothing, so it writes no audit row")

    monkeypatch.setattr(member_service, "get_pool", pool)
    monkeypatch.setattr(member_service, "TenantConn", no_tenant_conn)
    out = asyncio.run(member_routes.accept_invitation("tok", Claims({"sub": "u", "email": "a@b.co", "email_verified": True})))
    assert (out.tenant_id, out.role) == (T9, "member")
    assert len(conn.calls) == 1


def test_slug_available_route_answers_the_lookup_and_caps_the_length(monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from app.core import problem

    async def available(slug):
        return slug == "free"

    monkeypatch.setattr(service, "slug_available", available)
    app = FastAPI()
    problem.install(app)
    app.dependency_overrides[routes.get_profile_claims] = lambda: None
    app.include_router(routes.router)
    client = TestClient(app)
    assert client.get("/v1/me/tenant-slug-available", params={"slug": "free"}).json() == {"slug": "free", "available": True}
    assert client.get("/v1/me/tenant-slug-available", params={"slug": "taken"}).json()["available"] is False
    assert client.get("/v1/me/tenant-slug-available", params={"slug": "x" * 41}).status_code == 422
