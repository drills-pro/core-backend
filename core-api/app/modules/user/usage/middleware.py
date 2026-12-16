"""Authenticated-request middleware: count each tenant member as active once per UTC day."""
import logging

from app.core.tenancy import member_context
from app.modules.user.usage.service import record_member_active

logger = logging.getLogger(__name__)


async def member_activity_middleware(request, call_next):
    response = await call_next(request)
    member = member_context(request)
    if member is None:
        return response
    tenant_id, principal = member
    try:
        await record_member_active(tenant_id=tenant_id, principal=principal)
    except Exception:  # noqa: BLE001 - metering must not turn a served request into a 500
        logger.exception("failed to record member_active for tenant %s", tenant_id)
    return response
