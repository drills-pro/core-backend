"""/v1/admin/tenants through the real routers: Postgres faked at the connection.

Every read and write here is Postgres-only now. Zitadel is no longer asked about orgs, owners or
members; the tests that used to prove those integrations failed-soft are replaced by tests that
prove the back-office keeps answering from its own rows.
"""
import datetime
import json
import uuid

import asyncpg
import pytest

from app.core.enums import AdminAuditAction, AdminAuditEntity
from app.core.pagination import encode_token
from tests.modules.admin.conftest import AdminConn
from tests.support import audits

T1, T2, T3 = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
NOW = datetime.datetime(2026, 1, 1, tzinfo=datetime.timezone.utc)
URL = "/v1/admin/tenants"
LIST_SQL = "admin_tenant_stats"
ORGS_SQL = "SELECT id, zitadel_org_id, status FROM tenants"


def tenant_row(tid, name, org, status="active", **kw):
    return dict(
        id=tid, name=name, zitadel_org_id=org, status=status, plan_tier="free",
        created_at=NOW, project_count=2, member_count=3, **kw,
    )


def owner_row(tid, **kw):
    return dict(tenant_id=tid, user_id="u-human", display_name="Ada", email="ada@x", joined_at=NOW, **kw)


class TenantsConn(AdminConn):
    """The orgs query, then the keyset page of the ids it is handed (oldest first, LIMIT as asked)."""

    def __init__(self, rows, fetches=None):
        super().__init__(fetches=fetches, **{})
        self.rows = rows

    async def fetch(self, sql, *args):
        self.calls.append((sql, args))
        if LIST_SQL in sql:
            limit = int(sql.rsplit("LIMIT ", 1)[1])
            after = args[1:]  # (created_at, id) of the cursor, when there is one
            kept = [
                r for r in self.rows
                if r["id"] in args[0] and (not after or (r["created_at"], str(r["id"])) > (after[0], str(after[1])))
            ]
            return kept[:limit]
        if ORGS_SQL in sql:
            return [{"id": r["id"], "zitadel_org_id": r["zitadel_org_id"], "status": r["status"]} for r in self.rows]
        return await super().fetch(sql, *args)


def at(seconds):
    return NOW + datetime.timedelta(seconds=seconds)


@pytest.fixture
def three_tenants():
    rows = [
        tenant_row(T1, "A", "o1", "active"),
        tenant_row(T2, "B", "o2", "suspended"),
        tenant_row(T3, "C", None, "pending_delete"),
    ]
    return TenantsConn(
        [dict(r, created_at=at(i)) for i, r in enumerate(rows)],
        fetches={"admin_tenant_owners": [owner_row(T1)]},
    )


def test_listing_reads_its_own_status_and_owner(admin, three_tenants):
    res = admin(three_tenants).get(URL)
    assert res.status_code == 200
    items = res.json()["items"]
    assert [(r["name"], r["status"]) for r in items] == [("A", "active"), ("B", "suspended"), ("C", "pending")]
    assert items[0]["owner"] == {"user_id": "u-human", "display_name": "Ada", "login_name": "ada@x"}
    assert items[2]["owner"] is None  # no owner row
    assert res.json()["next_page_token"] is None
    assert res.headers["X-Total-Count"] == "3"
    assert json.loads(res.headers["X-Status-Counts"]) == {"active": 1, "suspended": 1, "pending": 1}


def test_status_filter_narrows_the_page_but_not_the_counts(admin, three_tenants):
    res = admin(three_tenants).get(URL, params={"status": "suspended"})
    assert [r["name"] for r in res.json()["items"]] == ["B"]
    assert res.headers["X-Total-Count"] == "1"
    assert json.loads(res.headers["X-Status-Counts"])["active"] == 1


def test_listing_pages_the_filtered_set(admin, three_tenants):
    first = admin(three_tenants).get(URL, params={"page_size": 1})
    assert [r["name"] for r in first.json()["items"]] == ["A"]
    assert first.json()["next_page_token"] == encode_token(at(0), T1)
    assert first.headers["X-Total-Count"] == "3"
    second = admin(three_tenants).get(URL, params={"page_size": 2, "page_token": first.json()["next_page_token"]})
    assert [r["name"] for r in second.json()["items"]] == ["B", "C"] and second.json()["next_page_token"] is None
    assert second.headers["X-Total-Count"] == "3"  # the filtered set, not what is left after the cursor


def test_a_status_filter_pages_the_narrowed_set(admin, three_tenants):
    res = admin(three_tenants).get(URL, params={"status": "active", "page_size": 1})
    assert [r["name"] for r in res.json()["items"]] == ["A"] and res.json()["next_page_token"] is None


def test_an_invalid_cursor_is_400(admin, three_tenants):
    res = admin(three_tenants).get(URL, params={"page_token": "garbage"})
    assert (res.status_code, res.json()["code"]) == (400, "invalid_page_token")


def test_listing_passes_the_filters_to_the_query(admin, three_tenants):
    admin(three_tenants).get(URL, params={"q": "ac", "plan_tier": "pro"})
    sql, args = three_tenants.calls[0]
    assert ORGS_SQL in sql and args[:2] == ("ac", "pro")


def test_listing_answers_without_zitadel(admin):
    res = admin(TenantsConn([tenant_row(T1, "A", None, "suspended")])).get(URL)
    assert res.status_code == 200
    assert (res.json()["items"][0]["status"], res.json()["items"][0]["owner"]) == ("suspended", None)


def test_summary_counts_in_postgres(admin):
    conn = AdminConn(
        rows={"admin_platform_stats": dict(tenant_count=4, tenant_count_30d=1, project_count=9, project_count_30d=2, member_count=7)},
        fetches={"SELECT status, count(*)": [{"status": "active", "count": 1}, {"status": "suspended", "count": 1}, {"status": "pending_delete", "count": 2}]},
    )
    res = admin(conn).get(f"{URL}/summary")
    assert res.status_code == 200
    assert res.json() == {
        "organizations": 4, "organizations_new_30d": 1, "projects": 9, "projects_new_30d": 2, "members": 7,
        "status_counts": {"active": 1, "suspended": 1, "pending": 2},
    }


# --- create ---------------------------------------------------------------------------------------------------

TEAM = {"id": uuid.uuid4(), "name": "Default", "created_at": NOW}


def created(plan="free", org=None, status="active"):
    return {"id": T1, "name": "Acme", "zitadel_org_id": org, "status": status, "plan_tier": plan, "created_at": NOW}


def test_create_inserts_a_tenant_and_its_default_team_without_zitadel(admin):
    conn = AdminConn(rows={"INSERT INTO tenants": created(), "INSERT INTO teams": TEAM})
    res = admin(conn).post(URL, json={"name": "  Acme  "})
    assert res.status_code == 201
    assert (res.json()["zitadel_org_id"], res.json()["status"]) == (None, "active")
    inserts = [args for sql, args in conn.calls if sql.startswith("INSERT INTO tenants")]
    assert inserts == [(None, "Acme", "free")]
    assert any(sql.startswith("INSERT INTO teams") for sql, _ in conn.calls)
    assert audits(conn) == [("ops-1", AdminAuditAction.TENANT_CREATE, AdminAuditEntity.TENANT, str(T1),
                             {"name": "Acme", "plan_tier": "free", "zitadel_org_id": None})]


def test_create_adopting_an_org_stores_the_mapping_and_calls_nobody(admin):
    conn = AdminConn(rows={"INSERT INTO tenants": created(org="existing"), "INSERT INTO teams": TEAM})
    res = admin(conn).post(URL, json={"name": "Acme", "zitadel_org_id": "existing"})
    assert (res.status_code, res.json()["status"]) == (201, "active")
    inserts = [args for sql, args in conn.calls if sql.startswith("INSERT INTO tenants")]
    assert inserts == [("existing", "Acme", "free")]


@pytest.mark.parametrize("body, code", [({"name": "   "}, "name_required"), ({"name": "x", "plan_tier": "gold"}, "invalid_plan_tier")])
def test_create_validates_before_touching_anything(admin, body, code):
    conn = AdminConn()
    res = admin(conn).post(URL, json=body)
    assert (res.status_code, res.json()["code"]) == (400, code)
    assert conn.calls == []


def test_create_maps_a_taken_org_mapping_to_409(admin):
    conn = AdminConn(rows={"INSERT INTO tenants": asyncpg.UniqueViolationError()})
    res = admin(conn).post(URL, json={"name": "Acme", "zitadel_org_id": "mine"})
    assert (res.status_code, res.json()["code"]) == (409, "org_already_mapped")


def test_create_a_duplicate_name_is_a_name_conflict(admin):
    error = asyncpg.UniqueViolationError()
    error.constraint = "tenants_slug_key"
    conn = AdminConn(rows={"INSERT INTO tenants": error})
    res = admin(conn).post(URL, json={"name": "Acme"})
    assert (res.status_code, res.json()["code"]) == (409, "name_taken")
    assert res.json()["detail"] == "a tenant named 'Acme' already exists"


# --- detail and sub-listings ------------------------------------------------------------------------------------

DETAIL = dict(tenant_row(T1, "A", "o1", "suspended"), settings={"members_can_create_projects": False}, dataset_count=4, model_count=5)


def test_detail_assembles_row_status_and_owner(admin):
    conn = AdminConn(
        rows={"admin_tenant_detail_stats": DETAIL},
        fetches={"admin_tenant_owners": [owner_row(T1)]},
    )
    res = admin(conn).get(f"{URL}/{T1}")
    body = res.json()
    assert res.status_code == 200
    assert (body["status"], body["owner"]["login_name"], body["dataset_count"], body["model_count"]) == ("suspended", "ada@x", 4, 5)
    assert body["settings"]["members_can_create_projects"] is False


def test_detail_of_an_unknown_tenant_is_404(admin):
    res = admin(AdminConn(rows={"admin_tenant_detail_stats": None})).get(f"{URL}/{T1}")
    assert (res.status_code, res.json()["code"]) == (404, "not_found")


def test_projects_and_datasets_are_the_sql_function_rows(admin):
    project = dict(id=uuid.uuid4(), name="P", status="active", task_type=None, visibility="internal", created_at=NOW,
                   dataset_count=1, model_count=0, model_name=None, model_version=None)
    dataset = dict(id=uuid.uuid4(), name="D", project_id=project["id"], project_name="P", import_status=None, created_at=NOW)
    conn = AdminConn(fetches={"admin_tenant_projects": [project], "admin_tenant_datasets": [dataset]})
    client = admin(conn)
    assert [p["name"] for p in client.get(f"{URL}/{T1}/projects").json()] == ["P"]
    assert [d["name"] for d in client.get(f"{URL}/{T1}/datasets").json()] == ["D"]
    assert [args for _, args in conn.calls] == [(T1,), (T1,)]


def member_row(sub, **kw):
    return dict(user_id=sub, roles=["project_admin"], projects=["P"], project_count=1, joined_at=NOW, **kw)


def test_members_join_principals_and_keep_unknown_ones(admin):
    conn = AdminConn(
        rows={"FROM tenants WHERE id": {"id": T1, "name": "A", "slug": "a"}},
        fetches={
            "admin_tenant_members": [member_row("u1"), member_row("gone")],
            "FROM principals": [{"sub": "u1", "display_name": "Ann", "email": "ann@mail"}],
        },
    )
    res = admin(conn).get(f"{URL}/{T1}/members")
    assert res.status_code == 200
    ann, gone = res.json()
    assert (ann["display_name"], ann["email"]) == ("Ann", "ann@mail")
    assert (gone["user_id"], gone["display_name"], gone["email"]) == ("gone", None, None)


def test_members_of_an_unknown_tenant_is_404(admin):
    res = admin(AdminConn(fetches={"FROM tenants WHERE id": None})).get(f"{URL}/{T1}/members")
    assert (res.status_code, res.json()["code"]) == (404, "not_found")


# --- create project ---------------------------------------------------------------------------------------------

PROJECT = dict(id=uuid.uuid4(), name="P", status="active", team_id=TEAM["id"], task_type="image-classification",
               visibility="private", default_access="read", gallery_published=False, created_at=NOW)
BODY = {"name": "P", "task_type": "image-classification"}


def test_create_project_lands_in_the_default_team_and_is_audited(admin):
    conn = AdminConn(rows={"FROM tenants WHERE id": {"id": T1, "name": "A", "slug": "a"}, "INSERT INTO projects": PROJECT},
                     vals={"FROM teams": TEAM["id"]})
    res = admin(conn).post(f"{URL}/{T1}/projects", json=BODY)
    assert res.status_code == 201
    assert res.json()["name"] == "P" and "team_id" not in res.json()
    insert = next(args for sql, args in conn.calls if sql.startswith("INSERT INTO projects"))
    assert insert == (T1, "P", TEAM["id"], "image-classification")
    assert any("audit_log" in sql for sql, _ in conn.calls)


def test_create_project_in_an_unknown_tenant_is_404(admin):
    res = admin(AdminConn(rows={"FROM tenants WHERE id": None})).post(f"{URL}/{T1}/projects", json=BODY)
    assert (res.status_code, res.json()["code"]) == (404, "not_found")


def test_create_project_in_a_tenant_without_a_team_is_409(admin):
    conn = AdminConn(rows={"FROM tenants WHERE id": {"id": T1, "name": "A", "slug": "a"}}, vals={"FROM teams": None})
    res = admin(conn).post(f"{URL}/{T1}/projects", json=BODY)
    assert (res.status_code, res.json()["code"]) == (409, "no_team")
    assert not any(sql.startswith("INSERT INTO projects") for sql, _ in conn.calls)


# --- settings and status ----------------------------------------------------------------------------------------

def test_settings_patch_merges_only_the_fields_sent(admin):
    conn = AdminConn(rows={"UPDATE tenants SET settings": {"settings": {"members_can_create_projects": False}}})
    res = admin(conn).patch(f"{URL}/{T1}/settings", json={"members_can_create_projects": False})
    assert res.status_code == 200
    assert res.json()["settings"] == {"members_can_create_projects": False, "require_review_before_training": True}
    assert conn.calls[0][1] == (T1, {"members_can_create_projects": False})
    assert audits(conn) == [("ops-1", AdminAuditAction.TENANT_UPDATE_SETTINGS, AdminAuditEntity.TENANT, str(T1), {"members_can_create_projects": False})]


def test_settings_patch_of_an_unknown_tenant_is_404(admin):
    conn = AdminConn(rows={"UPDATE tenants SET settings": None})
    res = admin(conn).patch(f"{URL}/{T1}/settings", json={"require_review_before_training": True})
    assert res.status_code == 404 and audits(conn) == []


def test_settings_patch_rejects_unknown_and_non_boolean_values(admin):
    client = admin(AdminConn())
    assert client.patch(f"{URL}/{T1}/settings", json={"surprise": True}).status_code == 422
    assert client.patch(f"{URL}/{T1}/settings", json={"members_can_create_projects": "yes"}).status_code == 422


def test_status_pending_delete_is_not_an_operator_switch(admin):
    conn = AdminConn()
    res = admin(conn).post(f"{URL}/{T1}/status", json={"status": "pending_delete"})
    assert (res.status_code, res.json()["code"]) == (400, "status_not_settable")
    assert conn.calls == []


def test_status_of_an_unknown_tenant_is_404(admin):
    res = admin(AdminConn(rows={"UPDATE tenants": None})).post(f"{URL}/{T1}/status", json={"status": "suspended"})
    assert res.status_code == 404


def test_status_change_writes_postgres_and_is_audited(admin):
    conn = AdminConn(rows={"UPDATE tenants": {"previous": "active", "org_id": ""}})
    assert admin(conn).post(f"{URL}/{T1}/status", json={"status": "suspended"}).status_code == 200
    assert audits(conn) == [("ops-1", AdminAuditAction.TENANT_SET_STATUS, AdminAuditEntity.TENANT, str(T1), {"status": "suspended"})]
