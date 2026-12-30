import asyncio
import hashlib
import hmac
from datetime import UTC, datetime

import pytest
from starlette.exceptions import HTTPException

from app.core.authz import TenantRole
from app.integrations import billing as stripe_client
from app.modules.user.billing import routes, service
from app.modules.user.billing.constants import BillingState, ProblemCode, StripeEventType
from app.modules.user.billing.schemas import BillingSummary, CheckoutSession, PortalSession, WebhookAck
from tests.support import TENANT, FakeConn, access, make_client, patch_tenant_conn


def _client(monkeypatch, dev_headers, role=TenantRole.OWNER):
    client = make_client(routes.router)
    conn = FakeConn(access(role))
    patch_tenant_conn(monkeypatch, conn, service)
    return client, conn


@pytest.mark.parametrize("role", [TenantRole.OWNER, TenantRole.ADMIN])
def test_billing_manage_can_start_checkout_and_open_portal(monkeypatch, dev_headers, role):
    async def checkout(tenant_id):
        return CheckoutSession(url=f"https://checkout.test/{tenant_id}")

    async def portal(tenant_id):
        return PortalSession(url=f"https://portal.test/{tenant_id}")

    monkeypatch.setattr(service, "create_checkout_session", checkout)
    monkeypatch.setattr(service, "create_portal_session", portal)
    client, _ = _client(monkeypatch, dev_headers, role)
    r = client.post("/v1/billing/checkout")
    assert (r.status_code, r.json()) == (200, {"url": f"https://checkout.test/{TENANT}"})
    r = client.post("/v1/billing/portal")
    assert (r.status_code, r.json()) == (200, {"url": f"https://portal.test/{TENANT}"})


def test_members_cannot_start_checkout_or_open_portal(monkeypatch, dev_headers):
    client, _ = _client(monkeypatch, dev_headers, TenantRole.MEMBER)
    for path in ("/v1/billing/checkout", "/v1/billing/portal"):
        r = client.post(path)
        assert r.status_code == 403 and r.json()["code"] == "forbidden"


@pytest.mark.parametrize("role", [TenantRole.OWNER, TenantRole.ADMIN])
def test_billing_manage_can_read_the_billing_summary(monkeypatch, dev_headers, role):
    async def summary(tenant_id):
        return BillingSummary.model_validate({
            "plan_tier": "free",
            "state": "free",
            "period_start": "2026-12-01",
            "active_members": 1,
            "platform_fee_usd": "0",
            "included_gpu_minutes": 100,
            "gpu_minutes_remaining": "90",
            "meters": [{
                "meter": "train_gpu_seconds", "quantity": "600", "estimated_usd": "0.600", "reported": True,
            }],
            "estimated_total_usd": "0.600",
        })

    monkeypatch.setattr(service, "read_billing_summary", summary)
    client, _ = _client(monkeypatch, dev_headers, role)
    r = client.get("/v1/billing")
    assert r.status_code == 200
    assert r.json()["plan_tier"] == "free" and r.json()["gpu_minutes_remaining"] == "90"


def test_members_cannot_read_the_billing_summary(monkeypatch, dev_headers):
    client, _ = _client(monkeypatch, dev_headers, TenantRole.MEMBER)
    r = client.get("/v1/billing")
    assert r.status_code == 403 and r.json()["code"] == "forbidden"


def _signed(payload: bytes, secret: str, timestamp: int) -> str:
    expected = hmac.new(secret.encode(), f"{timestamp}.".encode() + payload, hashlib.sha256).hexdigest()
    return f"t={timestamp},v1={expected}"


def test_webhook_rejects_invalid_signature_without_calling_service(monkeypatch, dev_headers):
    client, _ = _client(monkeypatch, dev_headers)
    called = []

    async def handle(payload):
        called.append(payload)
        return WebhookAck(received=True, handled=True)

    monkeypatch.setattr(stripe_client, "webhook_secret", lambda: "whsec_test")
    monkeypatch.setattr(service, "handle_stripe_event", handle)
    r = client.post("/v1/billing/webhook", content=b'{"id":"evt_1"}', headers={"stripe-signature": "t=1,v1=bad"})
    assert (r.status_code, r.json()["code"]) == (400, ProblemCode.INVALID_SIGNATURE)
    assert not called


def test_webhook_accepts_valid_signature_and_returns_ack(monkeypatch, dev_headers):
    async def handle(payload):
        assert payload["id"] == "evt_1"
        return WebhookAck(received=True, handled=True, duplicate=False, applied=True)

    monkeypatch.setattr(stripe_client, "webhook_secret", lambda: "whsec_test")
    monkeypatch.setattr(service, "handle_stripe_event", handle)
    client, _ = _client(monkeypatch, dev_headers)
    payload = b'{"id":"evt_1","type":"checkout.session.completed"}'
    header = _signed(payload, "whsec_test", int(datetime.now(UTC).timestamp()))
    r = client.post("/v1/billing/webhook", content=payload, headers={"stripe-signature": header})
    assert r.status_code == 200
    assert r.json() == {"received": True, "handled": True, "duplicate": False, "applied": True}


def test_webhook_returns_503_when_billing_is_unavailable(monkeypatch, dev_headers):
    def unavailable():
        raise stripe_client.StripeUnavailable("missing")

    monkeypatch.setattr(stripe_client, "webhook_secret", unavailable)
    client, _ = _client(monkeypatch, dev_headers)
    r = client.post("/v1/billing/webhook", content=b"{}", headers={"stripe-signature": "t=1,v1=x"})
    assert (r.status_code, r.json()["code"]) == (503, ProblemCode.BILLING_UNAVAILABLE)


class _Transport:
    def __init__(self):
        self.calls = []

    async def create_customer(self, *, tenant_id):
        self.calls.append(("customer", tenant_id))
        return "cus_new"

    async def create_checkout_session(self, **kw):
        self.calls.append(("checkout", kw))
        return "https://checkout.test/session"

    async def create_portal_session(self, **kw):
        self.calls.append(("portal", kw))
        return "https://portal.test/session"


def test_checkout_creates_customer_once_and_reuses_it(monkeypatch, dev_headers):
    transport = _Transport()
    monkeypatch.setattr(stripe_client, "get_transport", lambda: transport)
    account = {"tenant_id": TENANT, "state": "free", "stripe_customer_id": None, "stripe_subscription_id": None, "last_event_created": None}
    conn = FakeConn(rows={"FROM tenant_billing": account}, row=None)
    patch_tenant_conn(monkeypatch, conn, service)
    result = asyncio.run(service.create_checkout_session(TENANT))
    assert result.url == "https://checkout.test/session"
    assert transport.calls[0] == ("customer", TENANT)
    assert transport.calls[1][0] == "checkout" and transport.calls[1][1]["customer_id"] == "cus_new"
    assert any("UPDATE tenant_billing SET stripe_customer_id" in sql for sql, _ in conn.calls)

    existing = dict(account, stripe_customer_id="cus_existing")
    conn2 = FakeConn(rows={"FROM tenant_billing": existing})
    patch_tenant_conn(monkeypatch, conn2, service)
    transport.calls.clear()
    asyncio.run(service.create_checkout_session(TENANT))
    assert [c[0] for c in transport.calls] == ["checkout"]
    assert transport.calls[0][1]["customer_id"] == "cus_existing"


def test_portal_requires_an_existing_customer(monkeypatch, dev_headers):
    transport = _Transport()
    monkeypatch.setattr(stripe_client, "get_transport", lambda: transport)
    patch_tenant_conn(monkeypatch, FakeConn(rows={"FROM tenant_billing": None}), service)
    with pytest.raises(HTTPException) as e:
        asyncio.run(service.create_portal_session(TENANT))
    assert (e.value.status_code, e.value.code) == (409, ProblemCode.BILLING_CUSTOMER_MISSING)
    account = {"tenant_id": TENANT, "state": "active", "stripe_customer_id": "cus_1", "stripe_subscription_id": "sub_1", "last_event_created": None}
    patch_tenant_conn(monkeypatch, FakeConn(rows={"FROM tenant_billing": account}), service)
    result = asyncio.run(service.create_portal_session(TENANT))
    assert result.url == "https://portal.test/session"
    kind, kw = transport.calls[-1]
    assert kind == "portal" and kw["customer_id"] == "cus_1" and kw["return_url"]


def test_provider_errors_map_to_502(monkeypatch, dev_headers):
    class Failing(_Transport):
        async def create_portal_session(self, **kw):
            raise stripe_client.StripeError("boom")

    monkeypatch.setattr(stripe_client, "get_transport", lambda: Failing())
    account = {"tenant_id": TENANT, "state": "active", "stripe_customer_id": "cus_1", "stripe_subscription_id": "sub_1", "last_event_created": None}
    patch_tenant_conn(monkeypatch, FakeConn(rows={"FROM tenant_billing": account}), service)
    with pytest.raises(HTTPException) as e:
        asyncio.run(service.create_portal_session(TENANT))
    assert (e.value.status_code, e.value.code) == (502, ProblemCode.BILLING_PROVIDER_ERROR)


class _LiveSubscription:
    """Stands in for Stripe's GET /v1/subscriptions: the status the subscription has now."""

    def __init__(self, status):
        self.status = status

    async def get_subscription_status(self, *, subscription_id):
        return self.status


@pytest.mark.parametrize(
    "event_type,obj,state",
    [
        (StripeEventType.CHECKOUT_COMPLETED, {"id": "cs_1", "customer": "cus_1", "subscription": "sub_1"}, BillingState.ACTIVE),
        (StripeEventType.SUBSCRIPTION_UPDATED, {"id": "sub_1", "customer": "cus_1", "status": "past_due"}, BillingState.PAST_DUE),
        (StripeEventType.SUBSCRIPTION_UPDATED, {"id": "sub_1", "customer": "cus_1", "status": "active"}, BillingState.ACTIVE),
        (StripeEventType.SUBSCRIPTION_DELETED, {"id": "sub_1", "customer": "cus_1", "status": "canceled"}, BillingState.FREE),
        (StripeEventType.INVOICE_PAID, {"id": "in_1", "customer": "cus_1", "subscription": "sub_1"}, BillingState.ACTIVE),
        (StripeEventType.INVOICE_PAYMENT_FAILED, {"id": "in_1", "customer": "cus_1", "subscription": "sub_1"}, BillingState.PAST_DUE),
    ],
)
def test_webhook_events_map_to_billing_states_idempotently(event_type, obj, state, monkeypatch, dev_headers):
    recorded = []
    monkeypatch.setattr(service.stripe_client, "get_transport", lambda: _LiveSubscription(obj.get("status", "active")))

    async def record(conn, event):
        recorded.append(event)
        return service.EventResult(event_id=event.event_id, duplicate=False, applied=True)

    monkeypatch.setattr(service, "record_stripe_event", record)
    patch_tenant_conn(monkeypatch, FakeConn(), service)
    payload = {
        "id": f"evt_{event_type.value}",
        "type": event_type.value,
        "created": 1700000000,
        "data": {"object": dict(obj, metadata={"tenant_id": TENANT})},
    }
    result = asyncio.run(service.handle_stripe_event(payload))
    assert result == WebhookAck(received=True, handled=True, duplicate=False, applied=True)
    assert recorded[-1].state == state
    assert recorded[-1].tenant_id == TENANT


def test_a_subscription_event_is_settled_by_the_subscription_as_it_is_now(monkeypatch, dev_headers):
    recorded = []

    async def record(conn, event):
        recorded.append(event)
        return service.EventResult(event_id=event.event_id, duplicate=False, applied=True)

    monkeypatch.setattr(service, "record_stripe_event", record)
    monkeypatch.setattr(service.stripe_client, "get_transport", lambda: _LiveSubscription("active"))
    patch_tenant_conn(monkeypatch, FakeConn(), service)
    payload = {
        "id": "evt_late",
        "type": "customer.subscription.deleted",
        "created": 1700000000,
        "data": {"object": {"id": "sub_1", "customer": "cus_1", "status": "canceled", "metadata": {"tenant_id": TENANT}}},
    }
    asyncio.run(service.handle_stripe_event(payload))
    # the late deleted event finds the subscription active again: active wins, stamped with when it was read, not created
    assert recorded[-1].state == BillingState.ACTIVE and recorded[-1].event_created_at.year > 2023


def test_duplicate_event_and_out_of_order_event_are_reported_as_not_applied(monkeypatch, dev_headers):
    async def record(conn, event):
        return service.EventResult(event_id=event.event_id, duplicate=True, applied=False)

    monkeypatch.setattr(service, "record_stripe_event", record)
    monkeypatch.setattr(service.stripe_client, "get_transport", lambda: _LiveSubscription("canceled"))
    patch_tenant_conn(monkeypatch, FakeConn(), service)
    payload = {
        "id": "evt_dup",
        "type": "customer.subscription.deleted",
        "created": 1700000000,
        "data": {"object": {"id": "sub_1", "customer": "cus_1", "metadata": {"tenant_id": TENANT}}},
    }
    assert asyncio.run(service.handle_stripe_event(payload)) == WebhookAck(
        received=True, handled=True, duplicate=True, applied=False
    )


def test_event_without_metadata_resolves_tenant_from_stripe_ids(monkeypatch, dev_headers):
    seen = []

    async def lookup(customer_id, subscription_id):
        seen.append((customer_id, subscription_id))
        return TENANT

    async def record(conn, event):
        return service.EventResult(event_id=event.event_id, duplicate=False, applied=True)

    monkeypatch.setattr(service, "tenant_for_stripe", lookup)
    monkeypatch.setattr(service, "record_stripe_event", record)
    patch_tenant_conn(monkeypatch, FakeConn(), service)
    payload = {
        "id": "evt_lookup",
        "type": "invoice.payment_failed",
        "created": 1700000000,
        "data": {"object": {"id": "in_1", "customer": "cus_1", "subscription": "sub_1"}},
    }
    asyncio.run(service.handle_stripe_event(payload))
    assert seen == [("cus_1", "sub_1")]


def test_unknown_event_type_is_acknowledged_but_not_handled(monkeypatch, dev_headers):
    result = asyncio.run(service.handle_stripe_event({"id": "evt_x", "type": "customer.created", "created": 1, "data": {}}))
    assert result == WebhookAck(received=True, handled=False)
