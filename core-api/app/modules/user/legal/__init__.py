"""Legal document versions and append-only consent ledger."""
from app.modules.user.legal.constants import ConsentSource, LegalDocumentKind, ProblemCode
from app.modules.user.legal.routes import router
from app.modules.user.legal.schemas import ConsentAccept, ConsentsAccept, LegalDocument, PendingConsent
from app.modules.user.legal.service import accept, current_documents, list_current, pending_for, record_consents

__all__ = [
    "ConsentAccept",
    "ConsentSource",
    "ConsentsAccept",
    "LegalDocument",
    "LegalDocumentKind",
    "PendingConsent",
    "ProblemCode",
    "accept",
    "current_documents",
    "list_current",
    "pending_for",
    "record_consents",
    "router",
]
