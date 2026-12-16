"""Plan limits on project creation: the tier's project cap and idempotent retries."""
from app.core.enums import PlanTier, TaskType
from app.modules.user.projects import routes, service
from app.modules.user.projects.constants import ProblemCode
from tests.core.test_plan_limits import row as plan_row
from tests.modules.user.projects.test_project_routes import PROJECT_ROW
from tests.support import PROJECT, FakeConn, access, make_client, patch_tenant_conn

CREATE = "/v1/projects?name=second&task_type=tabular-regression"


def plan(tier=PlanTier.FREE, projects=1, seats=1, gpu=100):
    return plan_row(plan_tier=tier, projects={"max_projects_per_tenant": projects},
                    seats={"max_seats_per_tenant": seats}, gpu_minutes={"included_gpu_minutes_per_month": gpu})


def conn(*, tier=PlanTier.FREE, project_count=0, plan_projects=1, existing=None):
    return FakeConn(
        access(),
        row=PROJECT_ROW,
        rows={"FROM plan_limits": plan(tier, projects=plan_projects), "idempotency_key = $2": existing},
        vals={"pg_advisory_xact_lock": None, "SELECT count(*) FROM projects": project_count},
    )


def test_a_free_workspace_cannot_create_a_second_project(monkeypatch, dev_headers):
    c = make_client(routes.router)
    conn_ = conn(project_count=1)
    patch_tenant_conn(monkeypatch, conn_, service)
    r = c.post(CREATE)
    assert (r.status_code, r.json()["code"]) == (429, ProblemCode.TOO_MANY_PROJECTS)
    assert not any("INSERT INTO projects" in sql for sql, _ in conn_.calls)


def test_a_pro_workspace_can_reach_its_project_limit(monkeypatch, dev_headers):
    c = make_client(routes.router)
    patch_tenant_conn(monkeypatch, conn(tier=PlanTier.PRO, project_count=19, plan_projects=20), service)
    assert c.post(CREATE).status_code == 201
    patch_tenant_conn(monkeypatch, conn(tier=PlanTier.PRO, project_count=20, plan_projects=20), service)
    r = c.post(CREATE)
    assert (r.status_code, r.json()["code"]) == (429, ProblemCode.TOO_MANY_PROJECTS)


def test_a_retry_with_the_same_key_returns_the_original_even_at_the_limit(monkeypatch, dev_headers):
    c = make_client(routes.router)
    original = {**PROJECT_ROW, "name": "second", "task_type": TaskType.TABULAR_REGRESSION}
    conn_ = conn(project_count=1, existing=original)
    patch_tenant_conn(monkeypatch, conn_, service)
    r = c.post(CREATE, headers={"Idempotency-Key": "same-key"})
    assert r.status_code == 201 and r.json()["id"] == str(PROJECT)
    assert not any("INSERT INTO projects" in sql for sql, _ in conn_.calls)
    assert any("pg_advisory_xact_lock" in sql for sql, _ in conn_.calls)


def test_a_retry_with_a_different_request_is_409(monkeypatch, dev_headers):
    c = make_client(routes.router)
    original = {**PROJECT_ROW, "name": "other", "task_type": TaskType.TABULAR_REGRESSION}
    patch_tenant_conn(monkeypatch, conn(project_count=1, existing=original), service)
    r = c.post(CREATE, headers={"Idempotency-Key": "same-key"})
    assert (r.status_code, r.json()["code"]) == (409, ProblemCode.IDEMPOTENCY_MISMATCH)


def test_create_with_a_key_passes_the_key_to_the_insert(monkeypatch, dev_headers):
    c = make_client(routes.router)
    conn_ = conn(project_count=0)
    patch_tenant_conn(monkeypatch, conn_, service)
    assert c.post(CREATE, headers={"Idempotency-Key": "new-key"}).status_code == 201
    sql, args = next((sql, args) for sql, args in conn_.calls if sql.startswith("INSERT INTO projects"))
    assert "idempotency_key" in sql and "new-key" in args
