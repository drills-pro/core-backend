"""Plan entitlements on a real Postgres: the seeded tier rows, the project cap with idempotent retries, and the seat cap."""
import json

import pytest

from app.core.authz import Action, AuthzContext, InviteRole, TenantRole
from app.core.enums import PlanTier, TaskType
from app.core.problem import Problem
from app.modules.user.projects import service as projects
from app.modules.user.projects.constants import ProblemCode as ProjectCode
from app.modules.user.tenant_members import service as members
from app.modules.user.tenant_members.constants import ProblemCode as MemberCode
from app.modules.user.tenant_members.schemas import InvitationBody


def test_the_migration_seeds_the_entitlements_for_every_tier(two_tenants):
    t = two_tenants

    async def go():
        await t.conn.set_type_codec("jsonb", encoder=json.dumps, decoder=json.loads, schema="pg_catalog")
        rows = await t.conn.fetch(
            "SELECT plan_tier, projects->>'max_projects_per_tenant' AS projects, seats->>'max_seats_per_tenant' AS seats, "
            "gpu_minutes->>'included_gpu_minutes_per_month' AS gpu FROM plan_limits"
        )
        got = {r["plan_tier"]: (int(r["projects"]), int(r["seats"]), int(r["gpu"])) for r in rows}
        assert got[PlanTier.FREE] == (1, 1, 100)
        assert got[PlanTier.PRO] == (20, 25, 0)
        assert got[PlanTier.ENTERPRISE] == (200, 250, 0)
        assert got["internal"] == (200, 250, 0)

    t.run(go())


def test_free_has_one_project_and_a_pro_tenant_keeps_idempotent_project_creates(two_tenants):
    t = two_tenants
    ctx = AuthzContext(str(t.a), "u2", TenantRole.OWNER, None, frozenset(Action))

    async def go():
        await t.conn.set_type_codec("jsonb", encoder=json.dumps, decoder=json.loads, schema="pg_catalog")
        async with t.app_role():
            with pytest.raises(Problem) as e:
                await projects.create_project(ctx, "second", TaskType.TABULAR_REGRESSION, None)
            assert e.value.code == ProjectCode.TOO_MANY_PROJECTS
        await t.conn.execute("UPDATE tenants SET plan_tier = $2 WHERE id = $1", t.a, PlanTier.PRO)
        async with t.app_role():
            first = await projects.create_project(ctx, "second", TaskType.TABULAR_REGRESSION, None, "retry-key")
            again = await projects.create_project(ctx, "second", TaskType.TABULAR_REGRESSION, None, "retry-key")
            assert again.id == first.id
            with pytest.raises(Problem) as e:
                await projects.create_project(ctx, "different", TaskType.TABULAR_REGRESSION, None, "retry-key")
            assert e.value.code == ProjectCode.IDEMPOTENCY_MISMATCH
            count = await t.conn.fetchval("SELECT count(*) FROM projects WHERE tenant_id = $1", t.a)
            assert count == 2  # the seeded one plus the single new project
            other = AuthzContext(str(t.b), "u2", TenantRole.OWNER, None, frozenset(Action))
            with pytest.raises(Problem) as e:
                await projects.create_project(other, "second", TaskType.TABULAR_REGRESSION, None)
            assert e.value.code == ProjectCode.TOO_MANY_PROJECTS  # b is still on free, its own cap

    t.run(go())


def test_a_free_tenant_cannot_invite_and_a_pro_tenant_can_reach_twenty_five_seats(two_tenants):
    t = two_tenants
    ctx = AuthzContext(str(t.a), "u1", TenantRole.OWNER, None, frozenset(Action))
    body = InvitationBody(email="new@example.com", role=InviteRole.MEMBER)

    async def go():
        await t.conn.set_type_codec("jsonb", encoder=json.dumps, decoder=json.loads, schema="pg_catalog")
        async with t.app_role():
            with pytest.raises(Problem) as e:
                await members.invite(ctx, body)
            assert e.value.code == MemberCode.TOO_MANY_SEATS
        await t.conn.execute("UPDATE tenants SET plan_tier = $2 WHERE id = $1", t.a, PlanTier.PRO)
        # Seed: one member and one pending invitation = 2 seats; add 22 members to reach 24.
        await t.conn.execute(
            "INSERT INTO tenant_members (tenant_id, user_sub, role) "
            "SELECT $1, 'extra-' || i, 'member' FROM generate_series(2, 23) AS i", t.a
        )
        async with t.app_role():
            created = await members.invite(ctx, body)
            assert created.email == "new@example.com"
            with pytest.raises(Problem) as e:
                await members.invite(ctx, InvitationBody(email="over@example.com", role=InviteRole.MEMBER))
            assert e.value.code == MemberCode.TOO_MANY_SEATS

    t.run(go())
