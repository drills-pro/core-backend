"""/v1/admin/activity: the audit rows from Postgres, the actor's name from the global principals row."""
import datetime
import uuid

from tests.modules.admin.conftest import AdminConn

T1, T2 = uuid.uuid4(), uuid.uuid4()
NOW = datetime.datetime(2026, 1, 1, tzinfo=datetime.timezone.utc)
URL = "/v1/admin/activity"


def event(tenant, actor):
    return dict(id=uuid.uuid4(), tenant_id=tenant, tenant_name="T", project_id=None, project_name=None, actor=actor,
                action="create", entity_type="project", entity_id=None, created_at=NOW, total=3)


def conn_with(*events, principals=()):
    return AdminConn(fetches={
        "admin_activity(": list(events),
        "FROM principals": list(principals),
    })


def person(sub, name="Ann", email="ann@mail"):
    return {"sub": sub, "display_name": name, "email": email}


def test_rows_get_the_actor_name_from_principals(admin):
    res = admin(conn_with(event(T1, "sub"), event(T2, "sub"), event(T1, "stranger"), principals=[person("sub")])).get(URL)
    assert res.status_code == 200
    assert [r["actor_name"] for r in res.json()["items"]] == ["Ann", "Ann", None]
    assert res.headers["X-Total-Count"] == "3"


def test_a_principal_without_a_name_falls_back_to_the_email(admin):
    conn = conn_with(event(T1, "sub"), principals=[{"sub": "sub", "display_name": None, "email": "sub@mail"}])
    assert admin(conn).get(URL).json()["items"][0]["actor_name"] == "sub@mail"


def test_a_deleted_or_never_seen_actor_keeps_the_bare_subject(admin):
    res = admin(conn_with(event(T1, "gone"), principals=[])).get(URL)
    assert res.status_code == 200 and res.json()["items"][0]["actor_name"] is None


def test_an_empty_match_reports_zero_and_never_asks_principals(admin):
    conn = AdminConn(fetches={"admin_activity(": []})
    res = admin(conn).get(URL, params={"q": "nothing"})
    assert (res.json(), res.headers["X-Total-Count"]) == ({"items": [], "next_page_token": None}, "0")
    assert [sql for sql, _ in conn.calls] == [conn.calls[0][0]]  # only the activity query


def test_filters_reach_the_query_and_days_becomes_a_since_cutoff(admin):
    conn = conn_with()
    before = datetime.datetime.now(datetime.timezone.utc)
    admin(conn).get(URL, params={"q": "bob", "tenant_id": str(T1), "entity_type": "project", "days": 7, "page_size": 5})
    limit, after_ts, after_id, tenant, entity, q, since = conn.calls[0][1]
    assert (limit, after_ts, after_id, tenant, entity, q) == (6, None, None, T1, "project", "bob")  # one extra row signals the next page
    assert abs((before - since) - datetime.timedelta(days=7)) < datetime.timedelta(seconds=5)


def test_without_days_there_is_no_cutoff(admin):
    conn = conn_with()
    admin(conn).get(URL)
    assert conn.calls[0][1][-1] is None


def test_out_of_range_paging_is_422(admin):
    client = admin(conn_with())
    assert client.get(URL, params={"page_size": 0}).status_code == 422
    assert client.get(URL, params={"days": 0}).status_code == 422


def test_summary_is_the_stats_row(admin):
    conn = AdminConn(rows={"admin_activity_stats": {"events_today": 12, "tenants_today": 3}})
    res = admin(conn).get(f"{URL}/summary")
    assert (res.status_code, res.json()) == (200, {"events_today": 12, "tenants_today": 3})
