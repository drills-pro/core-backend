import asyncio
from datetime import UTC, date, datetime
from decimal import Decimal

from app.core.enums import PlanTier
from app.modules.user.billing import BillableMeter, BillingSummaryState, MonthlyUsage, service
from tests.core.test_plan_limits import row
from tests.support import TENANT, FakeConn

NOW = datetime(2026, 12, 16, 12, tzinfo=UTC)
USAGE = MonthlyUsage(
    period_start=date(2026, 12, 1),
    train_gpu_seconds=Decimal("600"),
    storage_gb_days=Decimal("10"),
    inference_cu_seconds=Decimal("5000"),
    predictions=Decimal("123"),
    active_members=2,
)


def _summary(monkeypatch, *, account, plan, usage=USAGE):
    async def fake_usage(conn, tenant_id, now=None):
        return usage

    monkeypatch.setattr(service, "monthly_usage", fake_usage)
    conn = FakeConn(rows={"FROM tenant_billing": account, "FROM plan_limits": plan})
    return asyncio.run(service.billing_summary(conn, TENANT, NOW))


def _account(state="free"):
    return {
        "tenant_id": TENANT,
        "state": state,
        "stripe_customer_id": None,
        "stripe_subscription_id": None,
        "last_event_created": None,
    }


def test_free_summary_reports_remaining_gpu_minutes_and_test_estimates(monkeypatch):
    plan = row(plan_tier=PlanTier.FREE, gpu_minutes={"included_gpu_minutes_per_month": 100})
    summary = _summary(monkeypatch, account=_account(), plan=plan)
    assert summary.plan_tier is PlanTier.FREE
    assert summary.state is BillingSummaryState.FREE
    assert summary.period_start == date(2026, 12, 1)
    assert summary.included_gpu_minutes == 100
    assert summary.gpu_minutes_remaining == Decimal("90")
    assert summary.platform_fee_usd == Decimal("0")
    assert summary.active_members == 2
    meters = {m.meter: m for m in summary.meters}
    assert meters[BillableMeter.TRAIN_GPU_SECONDS].quantity == Decimal("600")
    assert meters[BillableMeter.TRAIN_GPU_SECONDS].estimated_usd == Decimal("0.600")
    assert meters[BillableMeter.TRAIN_GPU_SECONDS].reported is True
    assert meters[BillableMeter.STORAGE_GB_DAYS].estimated_usd == Decimal("0.0070")
    assert meters[BillableMeter.INFERENCE_CU_SECONDS].estimated_usd == Decimal("0.10000")
    assert meters[BillableMeter.PREDICTIONS].estimated_usd == Decimal("0.01230")
    assert [m.reported for m in summary.meters if m.meter is not BillableMeter.TRAIN_GPU_SECONDS] == [False, False, False]
    assert summary.estimated_total_usd == Decimal("0.71930")


def test_free_summary_is_exhausted_once_the_monthly_gpu_allowance_is_used(monkeypatch):
    plan = row(plan_tier=PlanTier.FREE, gpu_minutes={"included_gpu_minutes_per_month": 100})
    usage = USAGE.model_copy(update={"train_gpu_seconds": Decimal("6000")})
    summary = _summary(monkeypatch, account=_account(), plan=plan, usage=usage)
    assert summary.state is BillingSummaryState.FREE_EXHAUSTED
    assert summary.gpu_minutes_remaining == Decimal("0")


def test_free_summary_without_a_plan_row_uses_the_fallback_and_stays_free(monkeypatch):
    summary = _summary(monkeypatch, account=_account(), plan=None)
    assert summary.state is BillingSummaryState.FREE
    assert summary.included_gpu_minutes == 0
    assert summary.gpu_minutes_remaining == Decimal("0")


def test_active_pro_summary_charges_the_platform_fee_and_drops_the_free_allowance(monkeypatch):
    plan = row(plan_tier=PlanTier.PRO, gpu_minutes={"included_gpu_minutes_per_month": 0})
    summary = _summary(monkeypatch, account=_account("active"), plan=plan)
    assert summary.plan_tier is PlanTier.PRO
    assert summary.state is BillingSummaryState.ACTIVE
    assert summary.gpu_minutes_remaining is None
    assert summary.platform_fee_usd == Decimal("18")
    assert summary.estimated_total_usd == Decimal("18.71930")


def test_past_due_pro_summary_keeps_the_plan_and_shows_past_due(monkeypatch):
    plan = row(plan_tier=PlanTier.PRO, gpu_minutes={"included_gpu_minutes_per_month": 0})
    summary = _summary(monkeypatch, account=_account("past_due"), plan=plan)
    assert summary.plan_tier is PlanTier.PRO
    assert summary.state is BillingSummaryState.PAST_DUE
    assert summary.gpu_minutes_remaining is None
