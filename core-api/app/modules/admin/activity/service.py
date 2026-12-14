"""Two sources per row:

    admin_activity()  the event, plus the tenant and project it names
                      (Postgres, SECURITY DEFINER: audit_log is
                      RLS-protected and this connection sets no
                      app.tenant_id, so a direct SELECT returns nothing)
    principals        who the actor is (audit_log stores the subject id,
                      and principals stores the last profile that subject
                      was seen with)

Neither can be unreachable on its own: both are one Postgres connection.
"""
import datetime
import uuid

from app.core.db import get_pool
from app.core.pagination import Page, PageParams, build_page, cursor_args, total_of
from app.modules.admin.activity.schemas import ActivityItem, ActivityStats

_ACTIVITY = "SELECT * FROM admin_activity($1, $2, $3, $4, $5, $6, $7)"
_STATS = "SELECT * FROM admin_activity_stats()"
_PRINCIPALS = "SELECT sub, display_name, email FROM principals WHERE sub = ANY($1::text[])"


async def list_activity(
    q: str | None, tenant_id: uuid.UUID | None, entity_type: str | None, days: int | None, page: PageParams
) -> tuple[Page[ActivityItem], int]:
    """One page of every recorded action, newest first, and the size of the filtered set."""
    since = None
    if days is not None:
        since = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=days)

    async with (await get_pool()).acquire() as conn:
        rows = await conn.fetch(_ACTIVITY, page.page_size + 1, *cursor_args(page.page_token), tenant_id, entity_type, q, since)
        names = await _actor_names(conn, {row["actor"] for row in rows})

    named = [dict(row, actor_name=names.get(row["actor"])) for row in rows]
    return build_page(named, page.page_size, ActivityItem), total_of(rows)


async def summary() -> ActivityStats:
    """`events_today` counts the database's day — the clock that stamped the
    rows — so it always agrees with what the listing groups under Today."""
    async with (await get_pool()).acquire() as conn:
        return ActivityStats.model_validate(dict(await conn.fetchrow(_STATS)))


async def _actor_names(conn, subjects: set[str]) -> dict[str, str]:
    """{subject: display name} for the actors this page names.

    A subject with no principals row (deleted, or never authenticated) is simply absent and the
    dashboard shows the bare subject id. No per-tenant fan-out: a principal is one person, whichever
    tenant the event names.
    """
    if not subjects:
        return {}
    rows = await conn.fetch(_PRINCIPALS, list(subjects))
    return {row["sub"]: row["display_name"] or row["email"] for row in rows if row["display_name"] or row["email"]}
