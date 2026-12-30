"""Who am I, and make my first tenant. Login itself is Zitadel's hosted OIDC flow: the SPA sends the
access token, core/auth.py verifies it, core/tenancy.py checks membership (ADR-021)."""
from http import HTTPStatus

from fastapi import APIRouter, Depends, Header, Query, Request

from app.core import rate_limit
from app.core.auth import Claims, get_claims, get_profile_claims
from app.core.authz import DefaultAccess, Role, TenantRole, Visibility, allowed_actions, public
from app.core.authz.policy import PROJECT_ACTIONS, TENANT_ACTIONS
from app.core.idempotency import IDEMPOTENCY_HEADER
from app.core.problem import Problem
from app.core.schemas import TENANT_SLUG_MAX_LENGTH
from app.modules.user.auth import service
from app.modules.user.auth.constants import (
    TENANT_KEY_MAX_LENGTH,
    TENANT_CREATE_IP_LIMIT,
    TENANT_CREATE_IP_RATE_KEY,
    TENANT_CREATE_USER_LIMIT,
    TENANT_CREATE_USER_RATE_KEY,
    VERIFY_SEND_USER_LIMIT,
    VERIFY_SEND_USER_RATE_KEY,
    VERIFY_STATUS_USER_LIMIT,
    VERIFY_STATUS_USER_RATE_KEY,
    ProblemCode,
)
from app.modules.user.auth.schemas import (
    EmailVerificationStatus,
    Me,
    ProjectCapabilities,
    SlugAvailability,
    TenantCreate,
    TenantCreated,
    TenantSummary,
)

router = APIRouter(prefix="/v1", tags=["auth"])


def _client_ip(request: Request) -> str:
    # Traefik appends the peer it saw, so the last hop is the one the client cannot forge.
    # ponytail: assumes exactly one trusted proxy in front; revisit if a CDN is added.
    forwarded = request.headers.get("x-forwarded-for", "")
    return forwarded.split(",")[-1].strip() or (request.client.host if request.client else "?")


def _capabilities(role: str) -> list[str]:
    return sorted(a.value for a in allowed_actions(TenantRole(role), None, None, ()) & TENANT_ACTIONS)


def _project_capabilities(role: str, rows) -> list[ProjectCapabilities]:
    """The project actions each visible project grants: what the console hides, the API already refuses."""
    out = []
    for row in rows:
        actions = allowed_actions(
            TenantRole(role), Visibility(row["visibility"]), DefaultAccess(row["default_access"]),
            (Role(r) for r in row["roles"] or ()),
        ) & PROJECT_ACTIONS
        if actions:
            out.append(ProjectCapabilities(id=row["project_id"], actions=sorted(a.value for a in actions)))
    return sorted(out, key=lambda p: str(p.id))


@router.get("/me", dependencies=[Depends(public)], response_model=Me)  # self-scoped: any valid token, no tenant yet
async def me(claims: Claims = Depends(get_profile_claims)):
    tenants = await service.sign_in(claims)
    # A user may belong to many tenants; capabilities are the tenant-level actions of the role held in each, and
    # projects carries the project-scoped ones so every screen can gate on the same decision the API makes.
    tenant_ids = [t["id"] for t in tenants]
    projects = await service.project_access(claims.subject, tenant_ids)
    pending = await service.pending_consents(claims.subject, tenant_ids)
    return Me(
        sub=claims.subject, email=claims.email, email_verified=claims.email_verified, name=claims.display_name,
        tenants=[
            TenantSummary(
                **dict(t), capabilities=_capabilities(t["role"]),
                projects=_project_capabilities(t["role"], projects.get(t["id"], [])),
                pending_consents=pending.get(t["id"], []),
            )
            for t in tenants
        ],
    )


@router.get("/me/tenant-slug-available", dependencies=[Depends(public)], response_model=SlugAvailability)  # signed in, no tenant yet
async def tenant_slug_available(slug: str = Query(max_length=TENANT_SLUG_MAX_LENGTH), claims: Claims = Depends(get_profile_claims)):
    """Whether a workspace handle is free: one indexed lookup. The create still decides if another request takes it first."""
    return SlugAvailability(slug=slug, available=await service.slug_available(slug))


@router.get("/me/email-verification", dependencies=[Depends(public)], response_model=EmailVerificationStatus)  # self-scoped
async def email_verification_status(claims: Claims = Depends(get_claims)):
    """Live from Zitadel, for the SPA to poll while the user opens the mail."""
    if not await rate_limit.check(VERIFY_STATUS_USER_RATE_KEY.format(claims.subject), VERIFY_STATUS_USER_LIMIT):
        raise Problem(HTTPStatus.TOO_MANY_REQUESTS, ProblemCode.TOO_MANY_ATTEMPTS, "too many attempts")
    return await service.verification_status(claims)


@router.post("/me/email-verification", status_code=204, dependencies=[Depends(public)])  # self-scoped: the caller's own email
async def send_email_verification(claims: Claims = Depends(get_profile_claims)):
    """Zitadel mails the caller a verification link, unless the email is verified already (409 email_already_verified)."""
    if not await rate_limit.check(VERIFY_SEND_USER_RATE_KEY.format(claims.subject), VERIFY_SEND_USER_LIMIT):
        raise Problem(HTTPStatus.TOO_MANY_REQUESTS, ProblemCode.TOO_MANY_ATTEMPTS, "an email was just sent; wait a minute")
    await service.send_verification(claims)


@router.post("/tenants", status_code=201, dependencies=[Depends(public)], response_model=TenantCreated)  # creates the caller's own tenant
async def create_tenant(
    body: TenantCreate,
    request: Request,
    claims: Claims = Depends(get_profile_claims),
    idempotency_key: str = Header(..., alias=IDEMPOTENCY_HEADER, min_length=1, max_length=TENANT_KEY_MAX_LENGTH),
):
    """Tenant, owner membership and Default team in one transaction: nothing outside Postgres to undo."""
    if not claims.email_verified:
        raise Problem(HTTPStatus.FORBIDDEN, ProblemCode.EMAIL_NOT_VERIFIED, "verify your email before creating a tenant")
    replay = await service.find_created(claims.subject, idempotency_key, body.name)  # costs no rate-limit budget
    if replay is not None:
        return replay
    if not (
        await rate_limit.check(TENANT_CREATE_USER_RATE_KEY.format(claims.subject), TENANT_CREATE_USER_LIMIT)
        and await rate_limit.check(TENANT_CREATE_IP_RATE_KEY.format(_client_ip(request)), TENANT_CREATE_IP_LIMIT)
    ):
        raise Problem(HTTPStatus.TOO_MANY_REQUESTS, ProblemCode.TOO_MANY_ATTEMPTS, "too many attempts")

    return await service.create_tenant(claims, body, idempotency_key)
