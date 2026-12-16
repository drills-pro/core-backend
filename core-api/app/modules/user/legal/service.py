import uuid

import asyncpg
from http import HTTPStatus

from app.core.db import get_pool
from app.core.problem import Problem, ProblemCode as SharedProblemCode
from app.core.tenant_conn import TenantConn
from app.modules.user.legal.constants import ConsentSource, ProblemCode
from app.modules.user.legal.schemas import ConsentAccept, LegalDocument, PendingConsent

_CURRENT_DOCS = """
SELECT DISTINCT ON (kind) id, kind, version, effective_at, url, sha256
FROM legal_documents
WHERE effective_at <= now()
ORDER BY kind, effective_at DESC, version DESC
"""
_INSERT_CONSENT = """
INSERT INTO consents (tenant_id, user_sub, kind, version, source)
VALUES ($1, $2, $3, $4, $5)
ON CONFLICT (tenant_id, user_sub, kind, version) DO NOTHING
"""
_PENDING = """
WITH current AS (
  SELECT DISTINCT ON (kind) kind, version, url
  FROM legal_documents
  WHERE effective_at <= now()
  ORDER BY kind, effective_at DESC, version DESC
)
SELECT current.kind, current.version, current.url
FROM current
WHERE NOT EXISTS (
  SELECT 1 FROM consents c
  WHERE c.user_sub = $1 AND c.kind = current.kind AND c.version = current.version
)
ORDER BY current.kind
"""


async def current_documents(conn) -> list[asyncpg.Record]:
    return await conn.fetch(_CURRENT_DOCS)


async def list_current() -> list[LegalDocument]:
    async with (await get_pool()).acquire() as conn:
        rows = await current_documents(conn)
    return [LegalDocument.model_validate(dict(row)) for row in rows]


async def record_consents(
    conn,
    tenant_id: str | uuid.UUID,
    user_sub: str,
    accepts: list[ConsentAccept],
    source: ConsentSource,
    *,
    require_all: bool = False,
) -> int:
    rows = await current_documents(conn)
    current = {(row["kind"], row["version"]) for row in rows}
    accepted = {(accept.kind.value, accept.version) for accept in accepts}
    stale = sorted(accepted - current)
    if stale:
        kind, version = stale[0]
        raise Problem(
            HTTPStatus.CONFLICT, ProblemCode.VERSION_NOT_CURRENT,
            "consent version is not current", kind=kind, version=version,
        )
    missing = sorted(current - accepted)
    if require_all and (not current or missing):
        raise Problem(
            HTTPStatus.PRECONDITION_REQUIRED, SharedProblemCode.CONSENT_REQUIRED,
            "accept the current legal documents",
            missing=[{"kind": kind, "version": version} for kind, version in missing],
        )
    for kind, version in sorted(accepted):
        await conn.execute(_INSERT_CONSENT, tenant_id, user_sub, kind, version, source.value)
    return len(accepted)


async def accept(tenant_id: str, user_sub: str, accepts: list[ConsentAccept]) -> None:
    async with TenantConn(tenant_id) as conn:
        await record_consents(conn, tenant_id, user_sub, accepts, ConsentSource.RECONSENT)


async def pending_for(user_sub: str, tenant_ids: list[uuid.UUID]) -> dict[uuid.UUID, list[PendingConsent]]:
    out: dict[uuid.UUID, list[PendingConsent]] = {}
    for tenant_id in tenant_ids:
        async with TenantConn(str(tenant_id)) as conn:
            rows = await conn.fetch(_PENDING, user_sub)
        out[tenant_id] = [PendingConsent.model_validate(dict(row)) for row in rows]
    return out
