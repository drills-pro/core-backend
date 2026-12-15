import uuid

from pydantic import BaseModel, Field

from app.core.authz import Action, TenantRole, TenantStatus
from app.core.schemas import TenantName, TenantSlug


class TenantCreate(BaseModel):
    name: TenantName
    slug: TenantSlug | None = None  # omitted: derived from the name


class TenantCreated(BaseModel):
    id: uuid.UUID
    name: str
    slug: str
    role: TenantRole = TenantRole.OWNER


class SlugAvailability(BaseModel):
    slug: str
    available: bool


class ProjectCapabilities(BaseModel):
    id: uuid.UUID
    actions: list[Action] = Field(description="Project-scoped actions the caller holds on this project")


class TenantSummary(BaseModel):
    id: uuid.UUID
    name: str
    slug: str
    role: TenantRole
    status: TenantStatus
    capabilities: list[Action] = Field(description="Tenant-level actions the role holds")
    projects: list[ProjectCapabilities] = Field(default_factory=list, description="Every project the caller can see, with what they may do there")


class EmailVerificationStatus(BaseModel):
    verified: bool = Field(description="Zitadel's current answer, which may be newer than the caller's token")


class Me(BaseModel):
    sub: str
    email: str | None
    email_verified: bool
    name: str | None
    tenants: list[TenantSummary]
