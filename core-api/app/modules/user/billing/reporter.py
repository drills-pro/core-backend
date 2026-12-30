import logging
from datetime import UTC, datetime, time, timedelta
from decimal import Decimal

from app.core.db import get_pool
from app.core.tenant_conn import TenantConn
from app.integrations import billing as stripe_client
from app.integrations.billing import StripeTransport
from app.modules.user.billing import service
from app.modules.user.billing.constants import (
    REPORTED_METERS,
    BillableMeter,
    MeterStatus,
)
from app.modules.user.billing.schemas import MeterReport

_CLAIM_INTENT = (
    "INSERT INTO billing_meter_ledger "
    "(tenant_id, meter, period_start, quantity, status, stripe_idempotency_key) "
    "VALUES ($1, $2, $3, $4, $5, $6) "
    "ON CONFLICT (tenant_id, meter, period_start) DO UPDATE SET "
    "quantity = EXCLUDED.quantity, status = EXCLUDED.status, last_error = NULL, updated_at = now() "
    "WHERE billing_meter_ledger.status <> $7 "
    "RETURNING tenant_id, meter, period_start, quantity, status, stripe_idempotency_key"
)
_GET_LEDGER = (
    "SELECT tenant_id, meter, period_start, quantity, status, stripe_idempotency_key "
    "FROM billing_meter_ledger WHERE tenant_id = $1 AND meter = $2 AND period_start = $3"
)
_MARK_REPORTED = (
    "UPDATE billing_meter_ledger SET status = $4, reported_at = now(), last_error = NULL, updated_at = now() "
    "WHERE tenant_id = $1 AND meter = $2 AND period_start = $3"
)
_MARK_FAILED = (
    "UPDATE billing_meter_ledger SET status = $4, last_error = $5, updated_at = now() "
    "WHERE tenant_id = $1 AND meter = $2 AND period_start = $3"
)
MAX_ERROR_LENGTH = 500
_BILLED_TENANTS = "SELECT tenant_id FROM billing_tenants_to_report()"
logger = logging.getLogger(__name__)


def _report_from_row(tenant_id: str, row, sent: bool) -> MeterReport:
    return MeterReport(
        tenant_id=tenant_id,
        meter=BillableMeter(row["meter"]),
        period_start=row["period_start"],
        quantity=Decimal(str(row["quantity"])),
        idempotency_key=row["stripe_idempotency_key"],
        status=MeterStatus(row["status"]),
        sent=sent,
    )


async def report_monthly_meter(
    tenant_id: str,
    transport: StripeTransport,
    *,
    meter: BillableMeter = BillableMeter.TRAIN_GPU_SECONDS,
    now: datetime | None = None,
) -> MeterReport:
    """Aggregate one meter for the tenant's current UTC month and report it at most once per key."""
    if meter not in REPORTED_METERS:
        raise ValueError("this meter is not reported to Stripe before the demo")
    period_start = service.current_period_start(now)
    async with TenantConn(tenant_id) as conn:
        usage = await service.monthly_usage(conn, tenant_id, now)
        account = await service.get_account(conn, tenant_id)
    quantity = usage.train_gpu_seconds
    key = service.meter_idempotency_key(tenant_id, meter, period_start)
    async with TenantConn(tenant_id) as conn:
        row = await conn.fetchrow(
            _CLAIM_INTENT, tenant_id, meter.value, period_start, quantity,
            MeterStatus.PENDING.value, key, MeterStatus.REPORTED.value,
        )
        if row is None:
            existing = await conn.fetchrow(_GET_LEDGER, tenant_id, meter.value, period_start)
            if existing is None:
                raise RuntimeError("billing meter ledger row disappeared")
            return _report_from_row(tenant_id, existing, sent=False)
        claimed = _report_from_row(tenant_id, row, sent=True)
    try:
        await transport.report_meter_usage(
            idempotency_key=key,
            tenant_id=tenant_id,
            meter=meter.value,
            quantity=claimed.quantity,
            period_start=period_start,
            customer_id=account.stripe_customer_id if account else None,
        )
    except Exception as exc:
        async with TenantConn(tenant_id) as conn:
            await conn.execute(
                _MARK_FAILED, tenant_id, meter.value, period_start, MeterStatus.FAILED.value, str(exc)[:MAX_ERROR_LENGTH]
            )
        raise
    async with TenantConn(tenant_id) as conn:
        await conn.execute(_MARK_REPORTED, tenant_id, meter.value, period_start, MeterStatus.REPORTED.value)
    return claimed.model_copy(update={"status": MeterStatus.REPORTED})


async def report_closed_periods(now: datetime | None = None) -> None:
    """Report last month's GPU usage for every paying tenant. A month's total is final once it closes, so one report
    per tenant and month is exact; the ledger makes a retry or a second tick a no-op. Runs as a leader poller."""
    transport = stripe_client.get_transport()
    last_day = service.current_period_start(now) - timedelta(days=1)
    pool = await get_pool()
    async with pool.acquire() as conn:
        tenants = await conn.fetch(_BILLED_TENANTS)
    for row in tenants:
        tenant_id = str(row["tenant_id"])
        try:
            await report_monthly_meter(tenant_id, transport, now=datetime.combine(last_day, time(12), tzinfo=UTC))
        except Exception:  # noqa: BLE001 - one tenant's failure must not stop the others; the ledger holds the error
            logger.exception("could not report the meter for tenant %s", tenant_id)

