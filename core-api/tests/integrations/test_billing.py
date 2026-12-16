import asyncio
import hashlib
import hmac
import json
from decimal import Decimal

import httpx
import pytest

from app.core import secret_files
from app.core.settings import settings
from app.integrations import billing


def _signed(payload: bytes, secret: str, timestamp: int) -> str:
    expected = hmac.new(secret.encode(), f"{timestamp}.".encode() + payload, hashlib.sha256).hexdigest()
    return f"t={timestamp},v1={expected}"


def test_webhook_signature_accepts_only_valid_fresh_signatures():
    payload = b'{"id":"evt_1"}'
    secret = "whsec_test"
    header = _signed(payload, secret, 1000)
    assert billing.verify_webhook_signature(payload, header, secret=secret, tolerance_seconds=300, now=1100)
    assert not billing.verify_webhook_signature(payload, header, secret=secret, tolerance_seconds=300, now=2000)
    assert not billing.verify_webhook_signature(b"{}", header, secret=secret, tolerance_seconds=300, now=1100)
    assert not billing.verify_webhook_signature(payload, None, secret=secret, tolerance_seconds=300, now=1100)
    assert not billing.verify_webhook_signature(payload, "t=bad,v1=x", secret=secret, tolerance_seconds=300, now=1100)


@pytest.fixture
def stripe_conf(monkeypatch, tmp_path):
    path = tmp_path / "stripe.json"
    path.write_text(json.dumps({"secret_key": "sk_test_123", "webhook_secret": "whsec_test"}))
    monkeypatch.setattr(settings.secrets, "stripe", path)
    secret_files._cache.clear()
    monkeypatch.setattr(settings.billing, "platform_price_id", "price_platform")
    monkeypatch.setattr(settings.billing, "train_gpu_seconds_price_id", "price_gpu")
    monkeypatch.setattr(settings.billing, "checkout_success_url", "https://app.test/ok")
    monkeypatch.setattr(settings.billing, "checkout_cancel_url", "https://app.test/cancel")
    monkeypatch.setattr(settings.billing, "portal_return_url", "https://app.test/settings")
    return path


def test_http_transport_uses_stripe_test_rest_endpoints_and_form_fields(stripe_conf):
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.path == "/v1/customers":
            return httpx.Response(200, json={"id": "cus_1"})
        if request.url.path == "/v1/checkout/sessions":
            return httpx.Response(200, json={"url": "https://checkout.test/session"})
        if request.url.path == "/v1/billing_portal/sessions":
            return httpx.Response(200, json={"url": "https://portal.test/session"})
        if request.url.path == "/v1/billing/meter_events":
            return httpx.Response(200, json={"identifier": "mtr_1"})
        return httpx.Response(404, json={})

    transport = billing.HttpStripeTransport(httpx.MockTransport(handler))
    assert asyncio.run(transport.create_customer(tenant_id="tenant-a")) == "cus_1"
    assert (
        asyncio.run(
            transport.create_checkout_session(
                customer_id="cus_1",
                tenant_id="tenant-a",
                success_url="https://app.test/ok",
                cancel_url="https://app.test/cancel",
            )
        )
        == "https://checkout.test/session"
    )
    assert (
        asyncio.run(transport.create_portal_session(customer_id="cus_1", return_url="https://app.test/settings"))
        == "https://portal.test/session"
    )
    assert (
        asyncio.run(
            transport.report_meter_usage(
                idempotency_key="key-1",
                tenant_id="tenant-a",
                meter="train_gpu_seconds",
                quantity=Decimal("12.5"),
                period_start="2026-12-01",
                customer_id="cus_1",
            )
        )
        == "mtr_1"
    )
    assert [r.url.path for r in seen] == [
        "/v1/customers",
        "/v1/checkout/sessions",
        "/v1/billing_portal/sessions",
        "/v1/billing/meter_events",
    ]
    assert all(r.headers["authorization"] == "Bearer sk_test_123" for r in seen)
    checkout = seen[1].content.decode()
    assert "mode=subscription" in checkout
    assert "customer=cus_1" in checkout
    assert "line_items%5B0%5D%5Bprice%5D=price_platform" in checkout
    assert "line_items%5B1%5D%5Bprice%5D=price_gpu" in checkout
    assert "subscription_data%5Bmetadata%5D%5Btenant_id%5D=tenant-a" in checkout
    assert seen[3].headers["idempotency-key"] == "key-1"
    assert "payload%5Bstripe_customer_id%5D=cus_1" in seen[3].content.decode()


def test_http_transport_rejects_live_keys_and_provider_errors(stripe_conf):
    stripe_conf.write_text(json.dumps({"secret_key": "sk_live_123", "webhook_secret": "whsec_test"}))
    secret_files._cache.clear()
    transport = billing.HttpStripeTransport(httpx.MockTransport(lambda r: httpx.Response(200, json={})))
    with pytest.raises(billing.StripeUnavailable):
        asyncio.run(transport.create_customer(tenant_id="tenant-a"))

    stripe_conf.write_text(json.dumps({"secret_key": "sk_test_123", "webhook_secret": "whsec_test"}))
    secret_files._cache.clear()
    failing = billing.HttpStripeTransport(httpx.MockTransport(lambda r: httpx.Response(500, json={"error": "down"})))
    with pytest.raises(billing.StripeError):
        asyncio.run(failing.create_customer(tenant_id="tenant-a"))


def test_checkout_requires_test_price_ids(stripe_conf, monkeypatch):
    monkeypatch.setattr(settings.billing, "platform_price_id", "")
    transport = billing.HttpStripeTransport(httpx.MockTransport(lambda r: httpx.Response(200, json={"url": "x"})))
    with pytest.raises(billing.StripeUnavailable):
        asyncio.run(
            transport.create_checkout_session(
                customer_id="cus_1", tenant_id="t", success_url="s", cancel_url="c"
            )
        )
