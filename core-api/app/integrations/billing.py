"""Stripe test-mode seam: hosted Checkout, Customer Portal, meter reporting and webhook signatures.

The transport is resolved through `get_transport()` so routes and tests can replace it without network
access. Secrets come from the optional `stripe` secret file; price ids and return URLs come from
`settings.billing`. Only test-mode keys are accepted (ADR-034).
"""
import hashlib
import hmac
import time
from decimal import Decimal
from typing import Protocol

import httpx

from app.core import secret_files
from app.core.settings import settings
STRIPE_SECRET_KEY_FIELD = "secret_key"
STRIPE_WEBHOOK_SECRET_FIELD = "webhook_secret"
STRIPE_TEST_SECRET_PREFIX = "sk_test_"
STRIPE_CHECKOUT_MODE = "subscription"
STRIPE_PLATFORM_FEE_QUANTITY = 1
STRIPE_EVENT_TENANT_METADATA = "tenant_id"
STRIPE_SIGNATURE_TIMESTAMP = "t"
STRIPE_SIGNATURE_V1 = "v1"


class StripeUnavailable(RuntimeError):
    """Stripe is not configured or its secret file is missing/not test mode."""


class StripeError(RuntimeError):
    """Stripe rejected a request or could not be reached."""


class StripeTransport(Protocol):
    async def report_meter_usage(
        self,
        *,
        idempotency_key: str,
        tenant_id: str,
        meter: str,
        quantity: Decimal,
        period_start,
        customer_id: str | None = None,
    ) -> str: ...

    async def create_customer(self, *, tenant_id: str) -> str: ...

    async def create_checkout_session(
        self, *, customer_id: str, tenant_id: str, success_url: str, cancel_url: str
    ) -> str: ...

    async def create_portal_session(self, *, customer_id: str, return_url: str) -> str: ...

    async def get_subscription_status(self, *, subscription_id: str) -> str: ...


def _stripe_secrets() -> dict:
    try:
        data = secret_files.get(secret_files.STRIPE)
    except secret_files.SecretError as e:
        raise StripeUnavailable(str(e)) from e
    if settings.billing.mode != "test":
        raise StripeUnavailable("Stripe billing is only configured for test mode")
    key = str(data.get(STRIPE_SECRET_KEY_FIELD, ""))
    if not key.startswith(STRIPE_TEST_SECRET_PREFIX):
        raise StripeUnavailable("Stripe billing requires a test-mode secret key")
    return data


def webhook_secret() -> str:
    data = _stripe_secrets()
    secret = str(data.get(STRIPE_WEBHOOK_SECRET_FIELD, ""))
    if not secret:
        raise StripeUnavailable("Stripe webhook secret is empty")
    return secret


def verify_webhook_signature(
    payload: bytes, header: str | None, *, secret: str, tolerance_seconds: int, now: int | None = None
) -> bool:
    """Verify a Stripe `t=...,v1=...` signature header and its timestamp tolerance."""
    if not header or not secret:
        return False
    timestamp = ""
    signatures: list[str] = []
    for part in header.split(","):
        key, sep, value = part.strip().partition("=")
        if not sep:
            continue
        if key == STRIPE_SIGNATURE_TIMESTAMP:
            timestamp = value
        elif key == STRIPE_SIGNATURE_V1 and value:
            signatures.append(value)
    if not timestamp or not signatures:
        return False
    try:
        sent_at = int(timestamp)
    except ValueError:
        return False
    current = int(time.time()) if now is None else now
    if tolerance_seconds >= 0 and abs(current - sent_at) > tolerance_seconds:
        return False
    expected = hmac.new(secret.encode(), f"{sent_at}.".encode() + payload, hashlib.sha256).hexdigest()
    return any(hmac.compare_digest(expected, candidate) for candidate in signatures)


class HttpStripeTransport:
    """Stripe REST client over httpx; the optional http_transport makes the HTTP seam injectable."""

    def __init__(self, http_transport: httpx.AsyncBaseTransport | None = None):
        self._http_transport = http_transport

    async def _post(self, path: str, data: dict[str, str], *, idempotency_key: str | None = None) -> dict:
        return await self._send("POST", path, data=data, idempotency_key=idempotency_key)

    async def _send(self, method: str, path: str, *, data: dict[str, str] | None = None, idempotency_key: str | None = None) -> dict:
        key = str(_stripe_secrets().get(STRIPE_SECRET_KEY_FIELD, ""))
        headers = {"Authorization": f"Bearer {key}", "Content-Type": "application/x-www-form-urlencoded"}
        if idempotency_key:
            headers["Idempotency-Key"] = idempotency_key
        try:
            async with httpx.AsyncClient(
                base_url=settings.billing.api_base,
                timeout=settings.billing.timeout_seconds,
                transport=self._http_transport,
            ) as client:
                response = await client.request(method, path, data=data, headers=headers)
        except httpx.HTTPError as e:
            raise StripeError("Stripe request failed") from e
        if response.status_code >= 400:
            raise StripeError(f"Stripe responded with status {response.status_code}")
        try:
            body = response.json()
        except ValueError as e:
            raise StripeError("Stripe returned a non-JSON response") from e
        if not isinstance(body, dict):
            raise StripeError("Stripe returned an unexpected response")
        return body

    async def get_subscription_status(self, *, subscription_id: str) -> str:
        body = await self._send("GET", f"/v1/subscriptions/{subscription_id}")
        status = body.get("status")
        if not isinstance(status, str) or not status:
            raise StripeError("Stripe response did not include a subscription status")
        return status

    @staticmethod
    def _url(body: dict) -> str:
        url = body.get("url")
        if not isinstance(url, str) or not url:
            raise StripeError("Stripe response did not include a session url")
        return url

    async def report_meter_usage(
        self,
        *,
        idempotency_key: str,
        tenant_id: str,
        meter: str,
        quantity: Decimal,
        period_start,
        customer_id: str | None = None,
    ) -> str:
        if not customer_id:
            raise StripeError("meter reporting needs the tenant's Stripe customer id")
        body = await self._post(
            "/v1/billing/meter_events",
            {
                "event_name": settings.billing.gpu_meter_event_name,
                "payload[stripe_customer_id]": customer_id,
                "payload[value]": str(quantity),
            },
            idempotency_key=idempotency_key,
        )
        return str(body.get("identifier", idempotency_key))

    async def create_customer(self, *, tenant_id: str) -> str:
        body = await self._post("/v1/customers", {f"metadata[{STRIPE_EVENT_TENANT_METADATA}]": tenant_id})
        customer_id = body.get("id")
        if not isinstance(customer_id, str) or not customer_id:
            raise StripeError("Stripe response did not include a customer id")
        return customer_id

    async def create_checkout_session(
        self, *, customer_id: str, tenant_id: str, success_url: str, cancel_url: str
    ) -> str:
        platform_price = settings.billing.platform_price_id
        gpu_price = settings.billing.train_gpu_seconds_price_id
        if not platform_price or not gpu_price:
            raise StripeUnavailable("Stripe test price ids are not configured")
        body = await self._post(
            "/v1/checkout/sessions",
            {
                "mode": STRIPE_CHECKOUT_MODE,
                "customer": customer_id,
                "success_url": success_url,
                "cancel_url": cancel_url,
                "client_reference_id": tenant_id,
                "subscription_data[metadata][tenant_id]": tenant_id,
                "line_items[0][price]": platform_price,
                "line_items[0][quantity]": str(STRIPE_PLATFORM_FEE_QUANTITY),
                "line_items[1][price]": gpu_price,
            },
        )
        return self._url(body)

    async def create_portal_session(self, *, customer_id: str, return_url: str) -> str:
        body = await self._post(
            "/v1/billing_portal/sessions",
            {"customer": customer_id, "return_url": return_url},
        )
        return self._url(body)


def get_transport() -> StripeTransport:
    return HttpStripeTransport()
