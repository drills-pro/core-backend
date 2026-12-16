"""Stripe transport seam; the HTTP client arrives with the webhook and checkout endpoints (DRILLS-71)."""
from datetime import date
from decimal import Decimal
from typing import Protocol


class StripeTransport(Protocol):
    async def report_meter_usage(
        self,
        *,
        idempotency_key: str,
        tenant_id: str,
        meter: str,
        quantity: Decimal,
        period_start: date,
    ) -> str:
        """Report usage to Stripe; retries with the same idempotency key must not report it twice."""
        ...
