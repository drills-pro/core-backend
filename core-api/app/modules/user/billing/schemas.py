import uuid
from datetime import date, datetime
from decimal import Decimal
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from app.core.enums import PlanTier
from app.modules.user.billing.constants import BillableMeter, BillingState, BillingSummaryState, MeterStatus, StripeEventType


class _Schema(BaseModel):
    model_config = ConfigDict(extra="forbid")


class BillingAccount(_Schema):
    tenant_id: uuid.UUID
    state: BillingState
    stripe_customer_id: str | None
    stripe_subscription_id: str | None
    last_event_created: datetime | None


class MonthlyUsage(_Schema):
    period_start: date
    train_gpu_seconds: Decimal
    storage_gb_days: Decimal
    inference_cu_seconds: Decimal
    predictions: Decimal
    active_members: int


class MeterReport(_Schema):
    tenant_id: str
    meter: BillableMeter
    period_start: date
    quantity: Decimal
    idempotency_key: str
    status: MeterStatus
    sent: bool


class BillingEvent(_Schema):
    event_id: str
    tenant_id: str
    event_type: StripeEventType
    state: BillingState
    event_created_at: datetime
    stripe_customer_id: str | None = None
    stripe_subscription_id: str | None = None
    payload: dict[str, Any] = Field(default_factory=dict)


class EventResult(_Schema):
    event_id: str
    duplicate: bool
    applied: bool


class CheckoutSession(_Schema):
    url: str


class PortalSession(_Schema):
    url: str


class WebhookAck(_Schema):
    received: bool = True
    handled: bool
    duplicate: bool = False
    applied: bool = False


class BillingMeterSummary(_Schema):
    meter: BillableMeter
    quantity: Decimal
    estimated_usd: Decimal
    reported: bool


class BillingSummary(_Schema):
    plan_tier: PlanTier
    state: BillingSummaryState
    period_start: date
    active_members: int
    platform_fee_usd: Decimal
    included_gpu_minutes: int
    gpu_minutes_remaining: Decimal | None
    meters: list[BillingMeterSummary]
    estimated_total_usd: Decimal
