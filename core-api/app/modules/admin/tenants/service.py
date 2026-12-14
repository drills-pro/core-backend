"""The back-office's view of tenants, assembled from Postgres alone:

    tenants          name, plan tier, status, created_at      (no RLS — core_app has a plain GRANT SELECT)
    admin_tenant_*() counters, the owner and the members      (SECURITY DEFINER: project_members,
                     tenant_members and audit_log are RLS-protected and this connection sets no app.tenant_id)
    principals       the person behind a subject              (no RLS)

Zitadel still authenticates people, but it is not read here. Provisioning, suspension, listing and
membership are platform facts now, so every read answers while the IdP is down and POST
/v1/admin/tenants no longer has to write two systems it cannot transact across.

The writes act *as* the tenant where its rows are RLS-protected: through TenantConn, the same
connection a user of that tenant would get, so a mistyped id fails the insert instead of landing a
row in the wrong tenant.
"""
import collections
import uuid
from http import HTTPStatus

import asyncpg

from app.core import admin_audit, task_types
from app.core.authz import TenantRole
from app.core.db import get_pool
from app.core.enums import AdminAuditAction, AdminAuditEntity, PlanTier, TaskType
from app.core.pagination import Page, PageParams
from app.core.problem import Problem, not_found
from app.core.tenant_conn import TenantConn
from app.core.tenant_settings import TenantSettings
from app.modules.admin.tenants.constants import IDENTITY_TO_STATUS, ORG_STATUSES, STATUS_TO_IDENTITY, ProblemCode
from app.modules.admin.tenants.schemas import (
    CreatedTenant,
    TenantDataset,
    TenantDetail,
    TenantListItem,
    TenantMember,
    TenantOwner,
    TenantPage,
    TenantProject,
    TenantSettingsOut,
    TenantsSummary,
    TenantStatusOut,
)
from app.modules.user import projects, teams
from app.modules.user import tenants as tenants_ctx
from app.modules.user.projects import CreatedProject
from app.modules.user.tenant_members import add_member

_TENANT_PROJECTS = "SELECT * FROM admin_tenant_projects($1)"
_TENANT_MEMBERS = "SELECT * FROM admin_tenant_members($1)"
_TENANT_DATASETS = "SELECT * FROM admin_tenant_datasets($1)"
_TENANT_OWNERS = "SELECT * FROM admin_tenant_owners($1)"
_PRINCIPALS = "SELECT sub, display_name, email FROM principals WHERE sub = ANY($1::text[])"


async def _owners(conn, tenant_ids: list[uuid.UUID]) -> dict[uuid.UUID, TenantOwner]:
    """{tenant_id: owner} for the tenants asked about; a tenant with no owner row is simply absent."""
    if not tenant_ids:
        return {}
    rows = await conn.fetch(_TENANT_OWNERS, tenant_ids)
    return {
        row["tenant_id"]: TenantOwner(user_id=row["user_id"], display_name=row["display_name"], login_name=row["email"])
        for row in rows
    }


async def _people(conn, subjects: set[str]) -> dict[str, dict]:
    """{subject: {display_name, email}} for everyone this page names."""
    if not subjects:
        return {}
    return {row["sub"]: dict(row) for row in await conn.fetch(_PRINCIPALS, list(subjects))}


def _member(row, person: dict | None) -> TenantMember:
    """A membership row plus the person behind it; a subject principals has never seen keeps the row, nameless."""
    email = person.get("email") if person else None
    return TenantMember(
        **dict(row),
        display_name=(person.get("display_name") or email) if person else None,
        email=email,
        login_name=email or row["user_id"],
    )


async def list_page(q: str | None, plan_tier: str | None, status: str | None, page: PageParams) -> TenantPage:
    """One keyset page of every tenant, newest last, filtered on name, plan and status.

    The whole filtered set's (id, status) is read first, the status filter narrows it, and the page
    (with its counters) is a keyset query over what is left. The ids are all that is held for the
    whole set; rows and owners are fetched for the page only."""
    async with (await get_pool()).acquire() as conn:
        orgs = await tenants_ctx.admin_orgs(conn, q, plan_tier)
        # Before the status filter, so a status-filtered request still knows
        # what the other tabs hold and a back-office UI doesn't have to ask
        # three times to label them.
        status_counts = collections.Counter(STATUS_TO_IDENTITY[org.status] for org in orgs)
        wanted = [org.id for org in orgs if status is None or STATUS_TO_IDENTITY[org.status] == status]
        rows = await tenants_ctx.admin_list(conn, wanted, page)
        owners = await _owners(conn, [row.id for row in rows.items])
    items = [
        TenantListItem(**{**row.model_dump(), "status": STATUS_TO_IDENTITY[row.status], "owner": owners.get(row.id)})
        for row in rows.items
    ]
    return TenantPage(
        page=Page(items=items, next_page_token=rows.next_page_token), total=len(wanted), status_counts=status_counts
    )


async def create_tenant(name: str, plan_tier: str, zitadel_org_id: str | None, actor: str) -> CreatedTenant:
    """The tenant row and its Default team — Postgres only.

    `zitadel_org_id` maps a legacy org that already exists; it is never created here. The row and
    the team are still two transactions (teams is RLS-protected and needs the tenant's own
    connection), so a failed team insert can leave a tenant without one. That is visible and
    repairable from the back-office, unlike an org that exists with no tenant mapping it.
    """
    name = name.strip()
    if not name:
        raise Problem(HTTPStatus.BAD_REQUEST, ProblemCode.NAME_REQUIRED, "name is required")
    if plan_tier not in PlanTier:
        tiers = tuple(t.value for t in PlanTier)
        raise Problem(HTTPStatus.BAD_REQUEST, ProblemCode.INVALID_PLAN_TIER, f"plan_tier must be one of {tiers}")

    tenant = await _insert_tenant(zitadel_org_id, name, plan_tier, actor)
    return CreatedTenant(**{**tenant.model_dump(), "status": STATUS_TO_IDENTITY[tenant.status]})


async def _insert_tenant(
    zitadel_org_id: str | None, name: str, plan_tier: str, actor: str
) -> tenants_ctx.AdminTenantCreated:
    async with (await get_pool()).acquire() as conn:
        try:
            async with conn.transaction():
                row = await tenants_ctx.insert_admin_tenant(conn, zitadel_org_id, name, plan_tier)
                detail = {"name": name, "plan_tier": plan_tier, "zitadel_org_id": zitadel_org_id}
                await admin_audit.record(conn, actor, AdminAuditAction.TENANT_CREATE, AdminAuditEntity.TENANT, row.id, detail)
        except asyncpg.UniqueViolationError as error:
            if getattr(error, "constraint", None) == "tenants_slug_key":
                raise Problem(HTTPStatus.CONFLICT, ProblemCode.NAME_TAKEN, f"a tenant named {name!r} already exists") from error
            raise Problem(
                HTTPStatus.CONFLICT, ProblemCode.ORG_ALREADY_MAPPED, f"org {zitadel_org_id} is already mapped to a tenant"
            ) from error

    # teams is RLS-protected, so the Default team is written as the tenant
    # rather than around it — the same connection its own members get.
    async with TenantConn(str(row.id)) as conn:
        await teams.create_team(conn, row.id, teams.DEFAULT_TEAM_NAME)
        if plan_tier == PlanTier.INTERNAL:
            await add_member(conn, row.id, actor, TenantRole.OWNER)
    return row


async def summary() -> TenantsSummary:
    """Platform-wide totals, counted in Postgres (admin_platform_stats(), admin_status_counts())
    rather than over the listing's rows, so the numbers don't stop at one page."""
    async with (await get_pool()).acquire() as conn:
        stats = await tenants_ctx.admin_platform_stats(conn)
        counts = await tenants_ctx.admin_status_counts(conn)

    return TenantsSummary(
        organizations=stats["tenant_count"],
        organizations_new_30d=stats["tenant_count_30d"],
        projects=stats["project_count"],
        projects_new_30d=stats["project_count_30d"],
        members=stats["member_count"],
        status_counts={identity: counts.get(IDENTITY_TO_STATUS[identity].value, 0) for identity in ORG_STATUSES},
    )


async def get_tenant(tenant_id: uuid.UUID) -> TenantDetail:
    """Identity, owner, status and counts of one tenant."""
    async with (await get_pool()).acquire() as conn:
        row = await tenants_ctx.admin_detail(conn, tenant_id)
        if row is None:
            raise not_found()
        owner = (await _owners(conn, [tenant_id])).get(tenant_id)

    return TenantDetail(**{**row.model_dump(), "status": STATUS_TO_IDENTITY[row.status], "owner": owner})


async def list_projects(tenant_id: uuid.UUID) -> list[TenantProject]:
    async with (await get_pool()).acquire() as conn:
        rows = await conn.fetch(_TENANT_PROJECTS, tenant_id)
    return [TenantProject.model_validate(dict(row)) for row in rows]


async def list_members(tenant_id: uuid.UUID) -> list[TenantMember]:
    """project_members holds the membership and principals holds the person, so each row is joined
    onto the other. A member principals has never seen keeps the row, as UNKNOWN: the membership is
    still real."""
    async with (await get_pool()).acquire() as conn:
        if await tenants_ctx.get_ref(conn, tenant_id) is None:
            raise not_found()
        rows = await conn.fetch(_TENANT_MEMBERS, tenant_id)
        people = await _people(conn, {row["user_id"] for row in rows})
    return [_member(row, people.get(row["user_id"])) for row in rows]


async def list_datasets(tenant_id: uuid.UUID) -> list[TenantDataset]:
    async with (await get_pool()).acquire() as conn:
        rows = await conn.fetch(_TENANT_DATASETS, tenant_id)
    return [TenantDataset.model_validate(dict(row)) for row in rows]


async def create_project(tenant_id: uuid.UUID, name: str, task_type: TaskType, actor: str) -> CreatedProject:
    """A project inside the tenant, as the tenant, under the same rules as the user-facing create."""
    async with (await get_pool()).acquire() as conn:
        await task_types.require_supported(conn, task_type)
        if await tenants_ctx.get_ref(conn, tenant_id) is None:
            raise not_found()

    async with TenantConn(str(tenant_id)) as conn:
        team_id = await teams.get_default_team_id(conn)
        if team_id is None:
            raise Problem(HTTPStatus.CONFLICT, ProblemCode.NO_TEAM, "tenant has no team; create one first")
        return await projects.create_project(conn, tenant_id, name, team_id, task_type, actor)


async def update_settings(tenant_id: uuid.UUID, settings: TenantSettings, actor: str) -> TenantSettingsOut:
    """A merge, not a replace: two operators on two switches don't overwrite each other."""
    changed = settings.model_dump(exclude_unset=True)
    async with (await get_pool()).acquire() as conn, conn.transaction():
        stored = await tenants_ctx.merge_settings(conn, tenant_id, changed)
        if stored is not None:
            await admin_audit.record(conn, actor, AdminAuditAction.TENANT_UPDATE_SETTINGS, AdminAuditEntity.TENANT, tenant_id, changed)
    if stored is None:
        raise not_found()
    return TenantSettingsOut(settings=TenantSettings.model_validate(stored))


async def set_status(tenant_id: uuid.UUID, status: str, actor: str) -> TenantStatusOut:
    """tenants.status is what require() enforces; the row lock keeps the owner's :delete out while it moves."""
    if status not in tenants_ctx.ADMIN_SETTABLE_STATUSES:
        raise Problem(HTTPStatus.BAD_REQUEST, ProblemCode.STATUS_NOT_SETTABLE, "status must be 'active' or 'suspended'")

    async with (await get_pool()).acquire() as conn, conn.transaction():
        changed = await tenants_ctx.set_status(conn, tenant_id, status)  # 409 for a pending_delete tenant
        if changed is None:
            raise not_found()
        await admin_audit.record(conn, actor, AdminAuditAction.TENANT_SET_STATUS, AdminAuditEntity.TENANT, tenant_id, {"status": status})

    return TenantStatusOut(status=status)
