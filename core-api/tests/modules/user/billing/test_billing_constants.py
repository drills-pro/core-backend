from datetime import UTC, date, datetime
from decimal import Decimal

import pytest

from app.modules.user.billing import (
    PLATFORM_FEE_USD_PER_ACTIVE_MEMBER,
    TEST_PRICE_BOOK,
    BillableMeter,
    current_period_start,
    meter_idempotency_key,
    price_platform_fee,
    price_usage,
)


def test_price_book_matches_adr_034_test_prices():
    assert PLATFORM_FEE_USD_PER_ACTIVE_MEMBER == Decimal("9")
    assert price_usage(BillableMeter.TRAIN_GPU_SECONDS, 600) == Decimal("0.6")
    assert price_usage(BillableMeter.STORAGE_GB_DAYS, 1000) == Decimal("0.7")
    assert price_usage(BillableMeter.INFERENCE_CU_SECONDS, 1000) == Decimal("0.02")
    assert price_usage(BillableMeter.PREDICTIONS, 1000) == Decimal("0.10")
    assert set(TEST_PRICE_BOOK) == set(BillableMeter)


def test_platform_fee_has_a_one_member_floor():
    assert price_platform_fee(0) == Decimal("9")
    assert price_platform_fee(3) == Decimal("27")


def test_period_and_idempotency_key_are_deterministic_per_tenant_meter_and_month():
    now = datetime(2026, 12, 16, 12, 30, tzinfo=UTC)
    period = current_period_start(now)
    assert period == date(2026, 12, 1)
    first = meter_idempotency_key("tenant-a", BillableMeter.TRAIN_GPU_SECONDS, period)
    assert first == meter_idempotency_key("tenant-a", BillableMeter.TRAIN_GPU_SECONDS, date(2026, 12, 1))
    assert first != meter_idempotency_key("tenant-b", BillableMeter.TRAIN_GPU_SECONDS, period)
    assert first != meter_idempotency_key("tenant-a", BillableMeter.PREDICTIONS, period)
    assert first != meter_idempotency_key("tenant-a", BillableMeter.TRAIN_GPU_SECONDS, date(2027, 1, 1))


@pytest.mark.parametrize("meter", [BillableMeter.STORAGE_GB_DAYS, BillableMeter.INFERENCE_CU_SECONDS, BillableMeter.PREDICTIONS])
def test_only_gpu_seconds_can_be_reported_before_the_demo(meter, monkeypatch):
    import asyncio

    from app.modules.user.billing import reporter

    with pytest.raises(ValueError):
        asyncio.run(reporter.report_monthly_meter("tenant-a", object(), meter=meter))
