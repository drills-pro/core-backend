from enum import StrEnum


class LegalDocumentKind(StrEnum):
    TERMS = "terms"
    PRIVACY = "privacy"


class ConsentSource(StrEnum):
    TENANT_CREATION = "tenant_creation"
    RECONSENT = "reconsent"


class ProblemCode(StrEnum):
    VERSION_NOT_CURRENT = "consent_version_not_current"
