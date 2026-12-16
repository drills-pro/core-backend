from datetime import UTC, date, datetime, time
from decimal import Decimal

from app.modules.user.billing.constants import BillableMeter, BillingState
from app.modules.user.billing.schemas import BillingAccount, BillingEvent, EventResult, MonthlyUsage
from app.modules.user.usage import UsageResource, UsageUnit

_GET_ACCOUNT = (
    "SELECT tenant_id, state, stripe_customer_id, stripe_subscription_id, last_event_created "
    "FROM tenant_billing WHERE tenant_id = $1"
)
_ENSURE_ACCOUNT = (
    "INSERT INTO tenant_billing (tenant_id, state) VALUES ($1, $2) "
    "ON CONFLICT (tenant_id) DO NOTHING "
    "RETURNING tenant_id, state, stripe_customer_id, stripe_subscription_id, last_event_created"
)
_SUM_USAGE = (
    "SELECT COALESCE(SUM(quantity), 0) FROM usage_events "
    "WHERE tenant_id = $1 AND resource_type = ANY($2::text[]) AND unit = $3 "
    "AND occurred_at >= $4 AND occurred_at < $5"
)
_ACTIVE_MEMBERS = (
    "SELECT count(DISTINCT principal) FROM usage_events "
    "WHERE tenant_id = $1 AND resource_type = $2 AND occurred_at >= $3 AND occurred_at < $4"
)
_INSERT_EVENT = (
    "INSERT INTO billing_events "
    "(event_id, tenant_id, event_type, state, stripe_customer_id, stripe_subscription_id, event_created_at, payload) "
    "VALUES ($1, $2, $3, $4, $5, $6, $7, $8) "
    "ON CONFLICT (event_id) DO NOTHING RETURNING event_id"
)
_UPSERT_ACCOUNT_FROM_EVENT = (
    "INSERT INTO tenant_billing "
    "(tenant_id, state, stripe_customer_id, stripe_subscription_id, last_event_created) "
    "VALUES ($1, $2, $3, $4, $5) "
    "ON CONFLICT (tenant_id) DO UPDATE SET "
    "state = EXCLUDED.state, stripe_customer_id = EXCLUDED.stripe_customer_id, "
    "stripe_subscription_id = EXCLUDED.stripe_subscription_id, "
    "last_event_created = EXCLUDED.last_event_created, updated_at = now() "
    "WHERE tenant_billing.last_event_created IS NULL "
    "OR tenant_billing.last_event_created <= EXCLUDED.last_event_created "
    "RETURNING tenant_id"
)


def period_window(period_start: date) -> tuple[datetime, datetime]:
    end = date(period_start.year + (period_start.month == 12), period_start.month % 12 + 1, 1)
    return (
        datetime.combine(period_start, time.min, tzinfo=UTC),
        datetime.combine(end, time.min, tzinfo=UTC),
    )


def current_period_start(now: datetime | None = None) -> date:
    now = (now or datetime.now(UTC)).astimezone(UTC)
    return date(now.year, now.month, 1)


def meter_idempotency_key(tenant_id: str, meter: BillableMeter, period_start: date) -> str:
    return f"drills-meter:{tenant_id}:{meter.value}:{period_start.isoformat()}"


async def get_account(conn, tenant_id: str) -> BillingAccount | None:
    row = await conn.fetchrow(_GET_ACCOUNT, tenant_id)
    return None if row is None else BillingAccount.model_validate(dict(row))


async def ensure_account(conn, tenant_id: str) -> BillingAccount:
    await conn.fetchrow(_ENSURE_ACCOUNT, tenant_id, BillingState.FREE)
    account = await get_account(conn, tenant_id)
    if account is None:
        raise RuntimeError("tenant billing account could not be created")
    return account


async def _sum(conn, tenant_id: str, resources: list[str], unit: str, start: datetime, end: datetime) -> Decimal:
    value = await conn.fetchval(_SUM_USAGE, tenant_id, resources, unit, start, end)
    return Decimal(str(value))


async def monthly_usage(conn, tenant_id: str, now: datetime | None = None) -> MonthlyUsage:
    period_start = current_period_start(now)
    start, end = period_window(period_start)
    gpu = await _sum(conn, tenant_id, [UsageResource.TRAINING], UsageUnit.GPU_SECONDS, start, end)
    storage = await _sum(
        conn, tenant_id, [UsageResource.STORAGE_DATASET, UsageResource.STORAGE_MODEL], UsageUnit.GB_DAYS, start, end
    )
    cu_seconds = await _sum(conn, tenant_id, [UsageResource.INFERENCE], UsageUnit.CU_SECONDS, start, end)
    predictions = await _sum(conn, tenant_id, [UsageResource.INFERENCE], UsageUnit.REQUESTS, start, end)
    active_members = await conn.fetchval(
        _ACTIVE_MEMBERS, tenant_id, UsageResource.MEMBER_ACTIVE, start, end
    )
    return MonthlyUsage(
        period_start=period_start,
        train_gpu_seconds=gpu,
        storage_gb_days=storage,
        inference_cu_seconds=cu_seconds,
        predictions=predictions,
        active_members=int(active_members),
    )


async def record_stripe_event(conn, event: BillingEvent) -> EventResult:
    """Store each Stripe event id once and apply it only when it is not older than the settled state."""
    inserted = await conn.fetchrow(
        _INSERT_EVENT,
        event.event_id,
        event.tenant_id,
        event.event_type.value,
        event.state.value,
        event.stripe_customer_id,
        event.stripe_subscription_id,
        event.event_created_at,
        event.payload,
    )
    if inserted is None:
        return EventResult(event_id=event.event_id, duplicate=True, applied=False)
    updated = await conn.fetchrow(
        _UPSERT_ACCOUNT_FROM_EVENT,
        event.tenant_id,
        event.state.value,
        event.stripe_customer_id,
        event.stripe_subscription_id,
        event.event_created_at,
    )
    return EventResult(event_id=event.event_id, duplicate=False, applied=updated is not None)
