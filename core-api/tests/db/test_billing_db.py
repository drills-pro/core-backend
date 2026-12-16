import asyncio
import json
import os
import uuid
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal

import asyncpg
import pytest

from app.core import tenant_conn
from app.modules.user.billing import (
    BillableMeter,
    BillingEvent,
    BillingState,
    BillingSummaryState,
    MeterStatus,
    StripeEventType,
    billing_summary,
    ensure_account,
    get_account,
    monthly_usage,
    record_stripe_event,
    report_monthly_meter,
)
from tests.db.conftest import DSN_ENV


class FakeTransport:
    def __init__(self, failures: int = 0, delay: float = 0):
        self.calls = []
        self.failures = failures
        self.delay = delay

    async def report_meter_usage(self, **kwargs):
        self.calls.append(kwargs)
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.failures:
            self.failures -= 1
            raise RuntimeError("stripe unavailable")
        return "usage-record"


async def insert_usage(conn, tenant_id, *, resource_type, quantity, unit, occurred_at, source_ref, principal=None):
    await conn.execute(
        "INSERT INTO usage_events (tenant_id, project_id, resource_type, principal, quantity, unit, occurred_at, source_ref, pricing_version) "
        "VALUES ($1, NULL, $2, $3, $4, $5, $6, $7, 'v1')",
        tenant_id, resource_type, principal, quantity, unit, occurred_at, source_ref,
    )


def test_monthly_usage_aggregates_the_current_month_and_reporter_is_retry_safe(two_tenants):
    t = two_tenants
    now = datetime.now(UTC)
    period_start = date(now.year, now.month, 1)
    start = datetime.combine(period_start, time.min, tzinfo=UTC)
    previous = start - timedelta(seconds=1)
    transport = FakeTransport(failures=1)

    async def go():
        await t.conn.set_type_codec("jsonb", encoder=json.dumps, decoder=json.loads, schema="pg_catalog")
        await t.conn.execute("DELETE FROM usage_events WHERE tenant_id = $1", t.a)
        await t.conn.execute("DELETE FROM billing_meter_ledger WHERE tenant_id = $1", t.a)
        await insert_usage(t.conn, t.a, resource_type="training", quantity=360, unit="gpu_seconds", occurred_at=start + timedelta(hours=1), source_ref="g1")
        await insert_usage(t.conn, t.a, resource_type="training", quantity=240, unit="gpu_seconds", occurred_at=start + timedelta(hours=2), source_ref="g2")
        await insert_usage(t.conn, t.a, resource_type="training", quantity=500, unit="gpu_seconds", occurred_at=previous, source_ref="old-gpu")
        await insert_usage(t.conn, t.b, resource_type="training", quantity=999, unit="gpu_seconds", occurred_at=start + timedelta(hours=1), source_ref="other-gpu")
        await insert_usage(t.conn, t.a, resource_type="storage_dataset", quantity=10, unit="gb_days", occurred_at=start + timedelta(hours=1), source_ref="s1")
        await insert_usage(t.conn, t.a, resource_type="inference", quantity=5000, unit="cu_seconds", occurred_at=start + timedelta(hours=1), source_ref="cu1")
        await insert_usage(t.conn, t.a, resource_type="inference", quantity=123, unit="requests", occurred_at=start + timedelta(hours=1), source_ref="p1")
        await insert_usage(t.conn, t.a, resource_type="member_active", principal="u1", quantity=1, unit="member_days", occurred_at=start + timedelta(hours=1), source_ref="ma1")
        await insert_usage(t.conn, t.a, resource_type="member_active", principal="u2", quantity=1, unit="member_days", occurred_at=start + timedelta(hours=1), source_ref="ma2")
        await insert_usage(t.conn, t.a, resource_type="member_active", principal="u1", quantity=1, unit="member_days", occurred_at=start + timedelta(hours=2), source_ref="ma3")

        async with t.as_tenant(t.a) as conn:
            usage = await monthly_usage(conn, str(t.a), now)
        assert usage.period_start == period_start
        assert usage.train_gpu_seconds == Decimal("600")
        assert usage.storage_gb_days == Decimal("10")
        assert usage.inference_cu_seconds == Decimal("5000")
        assert usage.predictions == Decimal("123")
        assert usage.active_members == 2

        with pytest.raises(RuntimeError):
            await report_monthly_meter(str(t.a), transport, now=now)
        failed = await t.conn.fetchrow(
            "SELECT status, quantity, last_error, stripe_idempotency_key FROM billing_meter_ledger WHERE tenant_id = $1 AND meter = $2",
            t.a, BillableMeter.TRAIN_GPU_SECONDS.value,
        )
        assert failed["status"] == MeterStatus.FAILED
        assert failed["quantity"] == Decimal("600")
        assert "stripe unavailable" in failed["last_error"]

        reported = await report_monthly_meter(str(t.a), transport, now=now)
        assert reported.status == MeterStatus.REPORTED
        assert reported.sent is True
        assert reported.quantity == Decimal("600")
        assert reported.idempotency_key == failed["stripe_idempotency_key"]
        assert [c["idempotency_key"] for c in transport.calls] == [reported.idempotency_key, reported.idempotency_key]
        assert all(c["meter"] == BillableMeter.TRAIN_GPU_SECONDS.value for c in transport.calls)

        again = await report_monthly_meter(str(t.a), transport, now=now)
        assert again.status == MeterStatus.REPORTED
        assert again.sent is False
        assert len(transport.calls) == 2
        rows = await t.conn.fetch(
            "SELECT meter, status, quantity FROM billing_meter_ledger WHERE tenant_id = $1", t.a
        )
        assert [(r["meter"], r["status"], r["quantity"]) for r in rows] == [
            (BillableMeter.TRAIN_GPU_SECONDS.value, MeterStatus.REPORTED, Decimal("600"))
        ]

    t.run(go())


def test_stripe_event_writes_are_idempotent_and_newest_event_wins(two_tenants):
    t = two_tenants
    t1 = datetime(2026, 12, 1, 10, tzinfo=UTC)
    t2 = t1 + timedelta(hours=1)
    t3 = t2 + timedelta(hours=1)

    def event(event_id, event_type, state, created, customer="cus_1", subscription="sub_1"):
        return BillingEvent(
            event_id=event_id, tenant_id=str(t.a), event_type=event_type, state=state,
            event_created_at=created, stripe_customer_id=customer, stripe_subscription_id=subscription,
            payload={"id": event_id},
        )

    async def go():
        await t.conn.set_type_codec("jsonb", encoder=json.dumps, decoder=json.loads, schema="pg_catalog")
        async with t.as_tenant(t.a) as conn:
            account = await ensure_account(conn, str(t.a))
            assert account.state == BillingState.FREE
            first = await record_stripe_event(
                conn, event("evt-1", StripeEventType.CHECKOUT_COMPLETED, BillingState.ACTIVE, t2)
            )
            assert await conn.fetchval("SELECT plan_tier FROM tenants WHERE id = $1", t.a) == "pro"
            duplicate = await record_stripe_event(
                conn, event("evt-1", StripeEventType.CHECKOUT_COMPLETED, BillingState.ACTIVE, t2)
            )
            older = await record_stripe_event(
                conn, event("evt-old", StripeEventType.INVOICE_PAYMENT_FAILED, BillingState.PAST_DUE, t1)
            )
            settled = await get_account(conn, str(t.a))
            assert settled.state == BillingState.ACTIVE
            assert settled.stripe_customer_id == "cus_1"
            assert settled.stripe_subscription_id == "sub_1"
            assert await conn.fetchval("SELECT plan_tier FROM tenants WHERE id = $1", t.a) == "pro"
            newest = await record_stripe_event(
                conn, event("evt-new", StripeEventType.SUBSCRIPTION_DELETED, BillingState.FREE, t3)
            )
            final = await get_account(conn, str(t.a))
            assert final.state == BillingState.FREE
            assert await conn.fetchval("SELECT plan_tier FROM tenants WHERE id = $1", t.a) == "free"

        assert (first.duplicate, first.applied) == (False, True)
        assert (duplicate.duplicate, duplicate.applied) == (True, False)
        assert (older.duplicate, older.applied) == (False, False)
        assert (newest.duplicate, newest.applied) == (False, True)

        async with t.as_tenant(t.b) as conn:
            bumped = await record_stripe_event(
                conn, BillingEvent(
                    event_id="evt-b", tenant_id=str(t.b), event_type=StripeEventType.INVOICE_PAID,
                    state=BillingState.PAST_DUE, event_created_at=t1,
                )
            )
            assert bumped.applied is True
            assert await get_account(conn, str(t.a)) is None  # a is hidden by RLS

    t.run(go())


def test_billing_summary_reads_only_this_tenants_month_and_derives_free_exhaustion(two_tenants):
    t = two_tenants
    now = datetime.now(UTC)
    start = datetime.combine(date(now.year, now.month, 1), time.min, tzinfo=UTC)

    async def go():
        await t.conn.set_type_codec("jsonb", encoder=json.dumps, decoder=json.loads, schema="pg_catalog")
        await t.conn.execute("UPDATE tenants SET plan_tier = 'free' WHERE id = ANY($1::uuid[])", [t.a, t.b])
        await t.conn.execute("DELETE FROM usage_events WHERE tenant_id = ANY($1::uuid[])", [t.a, t.b])
        await insert_usage(t.conn, t.a, resource_type="training", quantity=6000, unit="gpu_seconds",
                           occurred_at=start + timedelta(hours=1), source_ref=f"sum-a-{t.a}")
        await insert_usage(t.conn, t.b, resource_type="training", quantity=60, unit="gpu_seconds",
                           occurred_at=start + timedelta(hours=1), source_ref=f"sum-b-{t.b}")
        async with t.as_tenant(t.a) as conn:
            summary = await billing_summary(conn, str(t.a), now)
        assert summary.plan_tier.value == "free"
        assert summary.state is BillingSummaryState.FREE_EXHAUSTED
        assert summary.gpu_minutes_remaining == 0
        assert {m.meter: m.quantity for m in summary.meters}[BillableMeter.TRAIN_GPU_SECONDS] == Decimal("6000")
        async with t.as_tenant(t.b) as conn:
            other = await billing_summary(conn, str(t.b), now)
        assert other.state is BillingSummaryState.FREE
        assert other.gpu_minutes_remaining == Decimal("99")

    t.run(go())


class _Acquire:
    def __init__(self, queue):
        self.queue = queue
        self.conn = None

    async def __aenter__(self):
        self.conn = await self.queue.get()
        return self.conn

    async def __aexit__(self, *exc):
        self.queue.put_nowait(self.conn)


class _QueuePool:
    def __init__(self, connections):
        self.queue = asyncio.Queue()
        for conn in connections:
            self.queue.put_nowait(conn)

    def acquire(self):
        return _Acquire(self.queue)


def test_concurrent_reporter_attempts_share_one_ledger_row_and_idempotency_key(monkeypatch):
    async def go():
        dsn = os.environ[DSN_ENV]
        owner = await asyncpg.connect(dsn)
        tenant = uuid.uuid4()
        now = datetime.now(UTC)
        start = datetime.combine(date(now.year, now.month, 1), time.min, tzinfo=UTC)
        c1 = await asyncpg.connect(dsn)
        c2 = await asyncpg.connect(dsn)
        transport = FakeTransport(delay=0.05)
        try:
            await owner.execute("INSERT INTO tenants (id, name) VALUES ($1, 'concurrent')", tenant)
            await insert_usage(
                owner, tenant, resource_type="training", quantity=600, unit="gpu_seconds",
                occurred_at=start + timedelta(hours=1), source_ref=f"concurrent-{tenant}",
            )
            for conn in (c1, c2):
                await conn.set_type_codec("jsonb", encoder=json.dumps, decoder=json.loads, schema="pg_catalog")
                await conn.execute("SET ROLE core_app")
            pool = _QueuePool([c1, c2])

            async def get_pool():
                return pool

            monkeypatch.setattr(tenant_conn, "get_pool", get_pool)
            results = await asyncio.gather(
                report_monthly_meter(str(tenant), transport, now=now),
                report_monthly_meter(str(tenant), transport, now=now),
            )
            assert all(r.status == MeterStatus.REPORTED and r.quantity == Decimal("600") for r in results)
            assert len({r.idempotency_key for r in results}) == 1
            assert len(transport.calls) == 2
            assert len({c["idempotency_key"] for c in transport.calls}) == 1
            row = await owner.fetchrow(
                "SELECT count(*) AS n, max(status) AS status FROM billing_meter_ledger WHERE tenant_id = $1",
                tenant,
            )
            assert row["n"] == 1 and row["status"] == MeterStatus.REPORTED
            await report_monthly_meter(str(tenant), transport, now=now)
            assert len(transport.calls) == 2
        finally:
            for conn in (c1, c2):
                await conn.close()
            await owner.execute("DELETE FROM billing_events WHERE tenant_id = $1", tenant)
            await owner.execute("DELETE FROM billing_meter_ledger WHERE tenant_id = $1", tenant)
            await owner.execute("DELETE FROM tenant_billing WHERE tenant_id = $1", tenant)
            await owner.execute("DELETE FROM usage_events WHERE tenant_id = $1", tenant)
            await owner.execute("DELETE FROM tenants WHERE id = $1", tenant)
            await owner.close()

    asyncio.run(go())
