import json
from http import HTTPStatus

from fastapi import APIRouter, Depends, Request

from app.core.authz import Action, AuthzContext, public, require
from app.core.problem import Problem
from app.core.settings import settings
from app.integrations import billing as stripe_client
from app.modules.user.billing import service
from app.modules.user.billing.constants import (
    STRIPE_WEBHOOK_SIGNATURE_HEADER,
    ProblemCode,
)
from app.modules.user.billing.schemas import BillingSummary, CheckoutSession, PortalSession, WebhookAck

router = APIRouter(prefix="/v1", tags=["billing"])

_BILLING_UNAVAILABLE_DETAIL = "billing is not configured"
_INVALID_SIGNATURE_DETAIL = "billing webhook signature is invalid"
_INVALID_WEBHOOK_DETAIL = "invalid billing webhook event"


@router.get("/billing", response_model=BillingSummary)
async def get_billing(ctx: AuthzContext = Depends(require(Action.BILLING_MANAGE))):
    return await service.read_billing_summary(ctx.tenant_id)


@router.post("/billing/checkout", response_model=CheckoutSession)
async def create_checkout(ctx: AuthzContext = Depends(require(Action.BILLING_MANAGE))):
    return await service.create_checkout_session(ctx.tenant_id)


@router.post("/billing/portal", response_model=PortalSession)
async def create_portal(ctx: AuthzContext = Depends(require(Action.BILLING_MANAGE))):
    return await service.create_portal_session(ctx.tenant_id)


@router.post("/billing/webhook", response_model=WebhookAck, dependencies=[Depends(public)])
async def stripe_webhook(request: Request):
    body = await request.body()
    signature = request.headers.get(STRIPE_WEBHOOK_SIGNATURE_HEADER)
    try:
        secret = stripe_client.webhook_secret()
        valid = stripe_client.verify_webhook_signature(
            body,
            signature,
            secret=secret,
            tolerance_seconds=settings.billing.webhook_tolerance_seconds,
        )
    except stripe_client.StripeUnavailable as e:
        raise Problem(
            HTTPStatus.SERVICE_UNAVAILABLE, ProblemCode.BILLING_UNAVAILABLE, _BILLING_UNAVAILABLE_DETAIL
        ) from e
    if not valid:
        raise Problem(HTTPStatus.BAD_REQUEST, ProblemCode.INVALID_SIGNATURE, _INVALID_SIGNATURE_DETAIL)
    try:
        payload = json.loads(body)
    except (TypeError, ValueError) as e:
        raise Problem(HTTPStatus.BAD_REQUEST, ProblemCode.INVALID_WEBHOOK, _INVALID_WEBHOOK_DETAIL) from e
    if not isinstance(payload, dict):
        raise Problem(HTTPStatus.BAD_REQUEST, ProblemCode.INVALID_WEBHOOK, _INVALID_WEBHOOK_DETAIL)
    return await service.handle_stripe_event(payload)
