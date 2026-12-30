import uuid
from datetime import UTC, date, datetime, time
from decimal import Decimal
from http import HTTPStatus

from app.core import plan_limits
from app.core.db import get_pool
from app.core.enums import PlanTier
from app.core.problem import Problem
from app.core.tenant_conn import TenantConn
from app.integrations import billing as stripe_client
from app.core.settings import settings
from app.modules.user.billing.constants import (
    REPORTED_METERS,
    SECONDS_PER_MINUTE,
    STRIPE_ACTIVE_SUBSCRIPTION_STATUSES,
    STRIPE_ENDED_SUBSCRIPTION_STATUSES,
    STRIPE_EVENT_TENANT_METADATA,
    STRIPE_PAST_DUE_SUBSCRIPTION_STATUSES,
    BillableMeter,
    BillingState,
    BillingSummaryState,
    ProblemCode,
    StripeEventType,
    price_platform_fee,
    price_usage,
)
from app.modules.user.billing.schemas import (
    BillingAccount,
    BillingEvent,
    BillingMeterSummary,
    BillingSummary,
    CheckoutSession,
    EventResult,
    MonthlyUsage,
    PortalSession,
    WebhookAck,
)
from app.modules.user.usage import UsageResource, UsageUnit

_BILLING_UNAVAILABLE_DETAIL = "billing is not configured"
_BILLING_PROVIDER_ERROR_DETAIL = "billing provider request failed"
_BILLING_CUSTOMER_MISSING_DETAIL = "start checkout before opening the billing portal"
_BILLING_ALREADY_SUBSCRIBED_DETAIL = "this workspace already has a subscription; manage it in the billing portal"
_INVALID_WEBHOOK_DETAIL = "invalid billing webhook event"
_UNKNOWN_TENANT_DETAIL = "billing webhook does not match a workspace"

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
    "state = EXCLUDED.state, "
    "stripe_customer_id = COALESCE(EXCLUDED.stripe_customer_id, tenant_billing.stripe_customer_id), "
    "stripe_subscription_id = COALESCE(EXCLUDED.stripe_subscription_id, tenant_billing.stripe_subscription_id), "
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
    if updated is not None and event.state in (BillingState.ACTIVE, BillingState.FREE):
        await conn.fetchval(_SYNC_PLAN_TIER, event.tenant_id, event.state.value)
    return EventResult(event_id=event.event_id, duplicate=False, applied=updated is not None)


_ATTACH_CUSTOMER = (
    "UPDATE tenant_billing SET stripe_customer_id = COALESCE(stripe_customer_id, $2), updated_at = now() "
    "WHERE tenant_id = $1 "
    "RETURNING tenant_id, state, stripe_customer_id, stripe_subscription_id, last_event_created"
)
_TENANT_FOR_STRIPE = "SELECT billing_tenant_for_stripe($1, $2)"
_SYNC_PLAN_TIER = "SELECT billing_sync_plan_tier($1, $2)"


async def attach_customer(conn, tenant_id: str, customer_id: str) -> BillingAccount | None:
    row = await conn.fetchrow(_ATTACH_CUSTOMER, tenant_id, customer_id)
    return None if row is None else BillingAccount.model_validate(dict(row))


async def tenant_for_stripe(customer_id: str | None, subscription_id: str | None) -> str | None:
    if not customer_id and not subscription_id:
        return None
    async with (await get_pool()).acquire() as conn:
        found = await conn.fetchval(_TENANT_FOR_STRIPE, customer_id, subscription_id)
    return None if found is None else str(found)


def _invalid_webhook() -> Problem:
    return Problem(HTTPStatus.BAD_REQUEST, ProblemCode.INVALID_WEBHOOK, _INVALID_WEBHOOK_DETAIL)


def _stripe_id(value) -> str | None:
    if isinstance(value, dict):
        value = value.get("id")
    return value if isinstance(value, str) and value else None


def _metadata_tenant(obj: dict) -> str | None:
    metadata = obj.get("metadata")
    if isinstance(metadata, dict):
        value = metadata.get(STRIPE_EVENT_TENANT_METADATA)
        if isinstance(value, str) and value:
            return value
    details = obj.get("subscription_details")
    if isinstance(details, dict):
        nested = details.get("metadata")
        if isinstance(nested, dict):
            value = nested.get(STRIPE_EVENT_TENANT_METADATA)
            if isinstance(value, str) and value:
                return value
    value = obj.get("client_reference_id")
    if isinstance(value, str) and value:
        return value
    return None


def _state_for(event_type: StripeEventType, obj: dict) -> BillingState:
    if event_type == StripeEventType.SUBSCRIPTION_DELETED:
        return BillingState.FREE
    if event_type == StripeEventType.INVOICE_PAYMENT_FAILED:
        return BillingState.PAST_DUE
    if event_type in (StripeEventType.INVOICE_PAID, StripeEventType.CHECKOUT_COMPLETED):
        return BillingState.ACTIVE
    return _state_from_status(obj.get("status"))


def _state_from_status(status) -> BillingState:
    if not isinstance(status, str):
        raise _invalid_webhook()
    normalized = status.lower()
    if normalized in STRIPE_ACTIVE_SUBSCRIPTION_STATUSES:
        return BillingState.ACTIVE
    if normalized in STRIPE_PAST_DUE_SUBSCRIPTION_STATUSES:
        return BillingState.PAST_DUE
    if normalized in STRIPE_ENDED_SUBSCRIPTION_STATUSES:
        return BillingState.FREE
    raise _invalid_webhook()


def _stripe_problem(error: Exception) -> Problem:
    if isinstance(error, stripe_client.StripeUnavailable):
        return Problem(HTTPStatus.SERVICE_UNAVAILABLE, ProblemCode.BILLING_UNAVAILABLE, _BILLING_UNAVAILABLE_DETAIL)
    return Problem(HTTPStatus.BAD_GATEWAY, ProblemCode.BILLING_PROVIDER_ERROR, _BILLING_PROVIDER_ERROR_DETAIL)


async def create_checkout_session(tenant_id: str) -> CheckoutSession:
    transport = stripe_client.get_transport()
    async with TenantConn(tenant_id) as conn:
        account = await ensure_account(conn, tenant_id)
        customer_id = account.stripe_customer_id
    if account.state in (BillingState.ACTIVE, BillingState.PAST_DUE):  # a second checkout would be a second subscription
        raise Problem(HTTPStatus.CONFLICT, ProblemCode.BILLING_ALREADY_SUBSCRIBED, _BILLING_ALREADY_SUBSCRIBED_DETAIL)
    try:
        if not customer_id:
            customer_id = await transport.create_customer(tenant_id=tenant_id)
            async with TenantConn(tenant_id) as conn:
                attached = await attach_customer(conn, tenant_id, customer_id)
            customer_id = attached.stripe_customer_id if attached and attached.stripe_customer_id else customer_id
        url = await transport.create_checkout_session(
            customer_id=customer_id,
            tenant_id=tenant_id,
            success_url=settings.billing.checkout_success_url,
            cancel_url=settings.billing.checkout_cancel_url,
        )
    except (stripe_client.StripeUnavailable, stripe_client.StripeError) as e:
        raise _stripe_problem(e) from e
    return CheckoutSession(url=url)


async def create_portal_session(tenant_id: str) -> PortalSession:
    async with TenantConn(tenant_id) as conn:
        account = await get_account(conn, tenant_id)
    if account is None or not account.stripe_customer_id:
        raise Problem(
            HTTPStatus.CONFLICT, ProblemCode.BILLING_CUSTOMER_MISSING, _BILLING_CUSTOMER_MISSING_DETAIL
        )
    transport = stripe_client.get_transport()
    try:
        url = await transport.create_portal_session(
            customer_id=account.stripe_customer_id, return_url=settings.billing.portal_return_url
        )
    except (stripe_client.StripeUnavailable, stripe_client.StripeError) as e:
        raise _stripe_problem(e) from e
    return PortalSession(url=url)


_LIVE_STATE_EVENTS = (StripeEventType.SUBSCRIPTION_UPDATED, StripeEventType.SUBSCRIPTION_DELETED)


async def handle_stripe_event(payload: dict) -> WebhookAck:
    try:
        event_type = StripeEventType(str(payload.get("type")))
    except ValueError:
        return WebhookAck(received=True, handled=False)
    event_id = payload.get("id")
    created = payload.get("created")
    data = payload.get("data")
    obj = data.get("object") if isinstance(data, dict) else None
    if not isinstance(event_id, str) or not event_id or not isinstance(created, (int, float)) or not isinstance(obj, dict):
        raise _invalid_webhook()
    customer_id = _stripe_id(obj.get("customer"))
    is_subscription_object = event_type in (
        StripeEventType.SUBSCRIPTION_UPDATED,
        StripeEventType.SUBSCRIPTION_DELETED,
    )
    subscription_id = _stripe_id(obj.get("subscription")) or (_stripe_id(obj.get("id")) if is_subscription_object else None)
    state = _state_for(event_type, obj)
    stamp = datetime.fromtimestamp(int(created), UTC)
    if subscription_id and event_type in _LIVE_STATE_EVENTS:
        # Stripe's timestamps have whole seconds and events can arrive late: the subscription as it is now decides,
        # stamped with the time it was read, so an older event cannot overwrite it.
        live = await stripe_client.get_transport().get_subscription_status(subscription_id=subscription_id)
        state, stamp = _state_from_status(live), datetime.now(UTC)
    tenant_id = _metadata_tenant(obj)
    if not tenant_id:
        tenant_id = await tenant_for_stripe(customer_id, subscription_id)
    if not tenant_id:
        raise Problem(HTTPStatus.BAD_REQUEST, ProblemCode.UNKNOWN_TENANT, _UNKNOWN_TENANT_DETAIL)
    try:
        uuid.UUID(tenant_id)
    except ValueError as e:
        raise Problem(HTTPStatus.BAD_REQUEST, ProblemCode.UNKNOWN_TENANT, _UNKNOWN_TENANT_DETAIL) from e
    event = BillingEvent(
        event_id=event_id,
        tenant_id=tenant_id,
        event_type=event_type,
        state=state,
        event_created_at=stamp,
        stripe_customer_id=customer_id,
        stripe_subscription_id=subscription_id,
        payload=payload,
    )
    async with TenantConn(tenant_id) as conn:
        result = await record_stripe_event(conn, event)
    return WebhookAck(received=True, handled=True, duplicate=result.duplicate, applied=result.applied)


def _summary_state(
    plan_tier: PlanTier,
    account_state: BillingState,
    included_gpu_minutes: int,
    gpu_minutes_remaining: Decimal | None,
) -> BillingSummaryState:
    if account_state is BillingState.PAST_DUE:
        return BillingSummaryState.PAST_DUE
    if account_state is BillingState.ACTIVE:
        return BillingSummaryState.ACTIVE
    if plan_tier is PlanTier.FREE and included_gpu_minutes > 0 and gpu_minutes_remaining is not None and gpu_minutes_remaining <= 0:
        return BillingSummaryState.FREE_EXHAUSTED
    return BillingSummaryState.FREE


def _meter_quantities(usage: MonthlyUsage) -> dict[BillableMeter, Decimal]:
    return {
        BillableMeter.TRAIN_GPU_SECONDS: usage.train_gpu_seconds,
        BillableMeter.STORAGE_GB_DAYS: usage.storage_gb_days,
        BillableMeter.INFERENCE_CU_SECONDS: usage.inference_cu_seconds,
        BillableMeter.PREDICTIONS: usage.predictions,
    }


async def billing_summary(conn, tenant_id: str, now: datetime | None = None) -> BillingSummary:
    account = await get_account(conn, tenant_id)
    plan = await plan_limits.for_tenant(conn, tenant_id)
    plan_tier = plan.plan_tier if plan is not None else PlanTier.FREE
    included_gpu_minutes = (
        plan.gpu_minutes.included_gpu_minutes_per_month if plan is not None else plan_limits.FALLBACK_INCLUDED_GPU_MINUTES
    )
    usage = await monthly_usage(conn, tenant_id, now)
    gpu_minutes_remaining = None
    if plan_tier is PlanTier.FREE:
        used_minutes = usage.train_gpu_seconds / Decimal(SECONDS_PER_MINUTE)
        gpu_minutes_remaining = max(Decimal(0), Decimal(included_gpu_minutes) - used_minutes)
    account_state = account.state if account is not None else BillingState.FREE
    state = _summary_state(plan_tier, account_state, included_gpu_minutes, gpu_minutes_remaining)
    platform_fee = Decimal(0) if plan_tier is PlanTier.FREE else price_platform_fee(usage.active_members)
    meters = [
        BillingMeterSummary(
            meter=meter,
            quantity=quantity,
            estimated_usd=price_usage(meter, quantity),
            reported=meter in REPORTED_METERS,
        )
        for meter, quantity in _meter_quantities(usage).items()
    ]
    total = platform_fee + sum((m.estimated_usd for m in meters), Decimal(0))
    return BillingSummary(
        plan_tier=plan_tier,
        state=state,
        period_start=usage.period_start,
        active_members=usage.active_members,
        platform_fee_usd=platform_fee,
        included_gpu_minutes=included_gpu_minutes,
        gpu_minutes_remaining=gpu_minutes_remaining,
        meters=meters,
        estimated_total_usd=total,
    )


async def read_billing_summary(tenant_id: str, now: datetime | None = None) -> BillingSummary:
    async with TenantConn(tenant_id) as conn:
        return await billing_summary(conn, tenant_id, now)
