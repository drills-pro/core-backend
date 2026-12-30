"""Billing states, billable usage meters and the ADR-034 test-mode price book."""
from dataclasses import dataclass
from decimal import Decimal
from enum import StrEnum
from http import HTTPStatus


class BillingState(StrEnum):
    """Mirrors the tenant_billing.state CHECK."""

    FREE = "free"
    ACTIVE = "active"
    PAST_DUE = "past_due"


class MeterStatus(StrEnum):
    """Mirrors the billing_meter_ledger.status CHECK."""

    PENDING = "pending"
    REPORTED = "reported"
    FAILED = "failed"


class BillingSummaryState(StrEnum):
    """States the customer billing summary shows; free_exhausted is derived from the month's GPU usage."""

    FREE = "free"
    FREE_EXHAUSTED = "free_exhausted"
    ACTIVE = "active"
    PAST_DUE = "past_due"


class BillableMeter(StrEnum):
    """Mirrors the billing_meter_ledger.meter CHECK."""

    TRAIN_GPU_SECONDS = "train_gpu_seconds"
    STORAGE_GB_DAYS = "storage_gb_days"
    INFERENCE_CU_SECONDS = "inference_cu_seconds"
    PREDICTIONS = "predictions"


class StripeEventType(StrEnum):
    """Mirrors the billing_events.event_type CHECK."""

    CHECKOUT_COMPLETED = "checkout.session.completed"
    SUBSCRIPTION_UPDATED = "customer.subscription.updated"
    SUBSCRIPTION_DELETED = "customer.subscription.deleted"
    INVOICE_PAID = "invoice.paid"
    INVOICE_PAYMENT_FAILED = "invoice.payment_failed"


class ProblemCode(StrEnum):
    BILLING_UNAVAILABLE = "billing_unavailable"
    BILLING_PROVIDER_ERROR = "billing_provider_error"
    BILLING_CUSTOMER_MISSING = "billing_customer_missing"
    BILLING_ALREADY_SUBSCRIBED = "billing_already_subscribed"
    INVALID_SIGNATURE = "invalid_signature"
    INVALID_WEBHOOK = "invalid_webhook"
    UNKNOWN_TENANT = "unknown_tenant"


REPORTED_METERS = frozenset({BillableMeter.TRAIN_GPU_SECONDS})  # only GPU seconds reach Stripe before the demo (ADR-034)
STRIPE_TEST_SECRET_PREFIX = "sk_test_"
STRIPE_SECRET_KEY = "secret_key"
STRIPE_WEBHOOK_SECRET = "webhook_secret"
STRIPE_CHECKOUT_MODE = "subscription"
STRIPE_EVENT_TENANT_METADATA = "tenant_id"
STRIPE_PLATFORM_FEE_QUANTITY = 1
SECONDS_PER_MINUTE = 60
STRIPE_ACTIVE_SUBSCRIPTION_STATUSES = frozenset({"active", "trialing"})
STRIPE_PAST_DUE_SUBSCRIPTION_STATUSES = frozenset({"past_due", "unpaid", "incomplete"})
STRIPE_ENDED_SUBSCRIPTION_STATUSES = frozenset({"canceled", "incomplete_expired"})
STRIPE_WEBHOOK_SIGNATURE_HEADER = "stripe-signature"
STRIPE_SIGNATURE_TIMESTAMP = "t"
STRIPE_SIGNATURE_V1 = "v1"
HTTP_OK = HTTPStatus.OK
HTTP_BAD_REQUEST = HTTPStatus.BAD_REQUEST
HTTP_UNPROCESSABLE_ENTITY = HTTPStatus.UNPROCESSABLE_ENTITY

PLATFORM_FEE_USD_PER_ACTIVE_MEMBER = Decimal("9")
MIN_PLATFORM_FEE_MEMBERS = 1
TRAIN_GPU_SECOND_USD = Decimal("0.001")
INFERENCE_CU_SECOND_USD = Decimal("0.00002")
PREDICTIONS_USD_PER_THOUSAND = Decimal("0.10")
PREDICTIONS_PER_PRICE_UNIT = Decimal("1000")
STORAGE_GB_DAY_USD = Decimal("0.0007")


@dataclass(frozen=True)
class MeterPrice:
    usd: Decimal
    per_quantity: Decimal


# Fixed test-mode prices from ADR-034; constants, never editable through admin screens.
TEST_PRICE_BOOK: dict[BillableMeter, MeterPrice] = {
    BillableMeter.TRAIN_GPU_SECONDS: MeterPrice(TRAIN_GPU_SECOND_USD, Decimal("1")),
    BillableMeter.STORAGE_GB_DAYS: MeterPrice(STORAGE_GB_DAY_USD, Decimal("1")),
    BillableMeter.INFERENCE_CU_SECONDS: MeterPrice(INFERENCE_CU_SECOND_USD, Decimal("1")),
    BillableMeter.PREDICTIONS: MeterPrice(PREDICTIONS_USD_PER_THOUSAND, PREDICTIONS_PER_PRICE_UNIT),
}


def price_usage(meter: BillableMeter, quantity) -> Decimal:
    price = TEST_PRICE_BOOK[meter]
    return Decimal(str(quantity)) / price.per_quantity * price.usd


def platform_fee_quantity(active_members: int) -> int:
    """Active members of the tenant in the month, with the platform fee floor of one member."""
    return max(active_members, MIN_PLATFORM_FEE_MEMBERS)


def price_platform_fee(active_members: int) -> Decimal:
    return Decimal(platform_fee_quantity(active_members)) * PLATFORM_FEE_USD_PER_ACTIVE_MEMBER
