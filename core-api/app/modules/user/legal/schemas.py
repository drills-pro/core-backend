import uuid
from datetime import datetime

from pydantic import BaseModel, Field

from app.modules.user.legal.constants import LegalDocumentKind

CONSENT_VERSION_MAX_LENGTH = 64


class LegalDocument(BaseModel):
    id: uuid.UUID
    kind: LegalDocumentKind
    version: str
    effective_at: datetime
    url: str
    sha256: str | None = None


class PendingConsent(BaseModel):
    kind: LegalDocumentKind
    version: str
    url: str


class ConsentAccept(BaseModel):
    kind: LegalDocumentKind
    version: str = Field(min_length=1, max_length=CONSENT_VERSION_MAX_LENGTH)


class ConsentsAccept(BaseModel):
    documents: list[ConsentAccept] = Field(min_length=1, max_length=2)
