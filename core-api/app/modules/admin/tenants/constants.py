from enum import StrEnum

from app.core.authz import TenantStatus
from app.core.enums import IdentityStatus

# How a tenant's own status reads in the back-office, whose vocabulary predates
# tenants.status (a soft-deleted tenant is "pending", never "pending_delete").
STATUS_TO_IDENTITY = {
    TenantStatus.ACTIVE: IdentityStatus.ACTIVE,
    TenantStatus.SUSPENDED: IdentityStatus.SUSPENDED,
    TenantStatus.PENDING_DELETE: IdentityStatus.PENDING,
}
IDENTITY_TO_STATUS = {identity: status for status, identity in STATUS_TO_IDENTITY.items()}

# The statuses the listing's tabs and the summary's counts are keyed by.
ORG_STATUSES = (IdentityStatus.ACTIVE, IdentityStatus.SUSPENDED, IdentityStatus.PENDING)


class ProblemCode(StrEnum):
    NAME_REQUIRED = "name_required"
    NAME_TAKEN = "name_taken"
    INVALID_PLAN_TIER = "invalid_plan_tier"
    ORG_ALREADY_MAPPED = "org_already_mapped"
    NO_TEAM = "no_team"
    STATUS_NOT_SETTABLE = "status_not_settable"
