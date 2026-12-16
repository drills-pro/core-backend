from fastapi import APIRouter, Depends

from app.core.authz import public
from app.core.tenancy import get_actor, get_tenant_id
from app.modules.user.legal import service
from app.modules.user.legal.schemas import ConsentsAccept, LegalDocument

router = APIRouter(prefix="/v1", tags=["legal"])


@router.get("/legal/documents", dependencies=[Depends(public)], response_model=list[LegalDocument])
async def legal_documents():
    """Current terms and privacy versions with links to the SPA's own copy."""
    return await service.list_current()


@router.post("/consents", status_code=204, dependencies=[Depends(public)])
async def accept_consents(
    body: ConsentsAccept,
    tenant_id: str = Depends(get_tenant_id),
    actor: str = Depends(get_actor),
):
    await service.accept(tenant_id, actor, body.documents)
