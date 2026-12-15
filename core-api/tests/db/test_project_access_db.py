"""my_project_access: /v1/me's project gates ask the same rows accessible_project_ids lists."""
import uuid

from app.core.authz import DefaultAccess, Role, TenantRole, Visibility

_MINE = "SELECT tenant_id, project_id, visibility::text, default_access::text, roles FROM my_project_access($1, $2)"
_ACCESSIBLE = "SELECT accessible_project_ids AS project_id FROM accessible_project_ids($1, $2)"


def test_my_project_access_matches_accessible_projects(two_tenants):
    t = two_tenants
    internal, hidden, bound = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()

    async def go():
        # The seeded project is internal (the default) and binds u1 as viewer; three more cover internal, private, and another binding.
        for project_id, name, visibility, access in (
            (internal, "internal", Visibility.INTERNAL, DefaultAccess.EDIT),
            (hidden, "hidden", Visibility.PRIVATE, DefaultAccess.READ),
            (bound, "bound", Visibility.PRIVATE, DefaultAccess.READ),
        ):
            await t.conn.execute(
                "INSERT INTO projects (id, tenant_id, name, visibility, default_access) VALUES ($1, $2, $3, $4, $5)",
                project_id, t.a, name, visibility.value, access.value,
            )
        await t.conn.execute(
            "INSERT INTO tenant_members (tenant_id, user_sub, role) VALUES ($1, 'boss', $2), ($1, 'member', $3), ($1, 'onlya', $4)",
            t.a, TenantRole.ADMIN, TenantRole.MEMBER, TenantRole.MEMBER,
        )
        await t.conn.execute("INSERT INTO project_members (tenant_id, project_id, user_sub, role) VALUES ($1, $2, 'member', $3)",
                             t.a, bound, Role.VIEWER)
        seeded = await t.conn.fetchval("SELECT id FROM projects WHERE tenant_id = $1 AND name = 'project'", t.a)

        async with t.app_role() as conn:
            rows = await conn.fetch(_MINE, "u1", [t.a])
            assert {r["project_id"] for r in rows} == {seeded, internal}  # u1 member: bound + internal, not hidden
            assert [r["roles"] for r in rows if r["project_id"] == seeded] == [["viewer"]]
            assert [r["roles"] for r in rows if r["project_id"] == internal] == [[]]
            assert {r["project_id"] for r in await conn.fetch(_MINE, "member", [t.a])} == {seeded, internal, bound}  # internal projects + bound private
            assert {r["project_id"] for r in await conn.fetch(_MINE, "boss", [t.a])} == {seeded, internal, hidden, bound}
            only_a = await conn.fetch(_MINE, "onlya", [t.a, t.b])  # member of a only: b returns nothing
            assert {r["project_id"] for r in only_a} == {seeded, internal} and {r["tenant_id"] for r in only_a} == {t.a}
            accessible = {r["project_id"] for r in await conn.fetch(_ACCESSIBLE, "u1", t.a)}
            assert accessible == {r["project_id"] for r in rows}

    t.run(go())
