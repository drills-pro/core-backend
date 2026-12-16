from enum import StrEnum


class ProjectStatus(StrEnum):
    """Mirrors the projects.status CHECK constraint."""

    ACTIVE = "active"
    ARCHIVED = "archived"
    PENDING_DELETE = "pending_delete"


PROJECT_RETENTION_DAYS = 30  # a deleted project stays restorable this long (planning/03 grace period)


class AuditAction(StrEnum):
    CREATE = "create"
    UPDATE = "update"
    DELETE = "delete"
    RESTORE = "restore"
    SET_MEMBER_ROLES = "set_member_roles"
    REMOVE_MEMBER = "remove_member"


class EntityType(StrEnum):
    PROJECT = "project"
    PROJECT_MEMBER = "project_member"


class DeployStrategy(StrEnum):
    MAIN = "main"
    LATEST = "latest"


class ProblemCode(StrEnum):
    LAST_PROJECT_ADMIN = "last_project_admin"
    NOT_A_TENANT_MEMBER = "not_a_tenant_member"
    NOT_PENDING_DELETE = "not_pending_delete"
    NOTHING_TO_UPDATE = "nothing_to_update"
    STATUS_NOT_SETTABLE = "status_not_settable"
    TOO_MANY_PROJECTS = "too_many_projects"
    IDEMPOTENCY_MISMATCH = "idempotency_mismatch"


NOTHING_TO_UPDATE = "nothing to update"
STATUS_NOT_SETTABLE = "status must be 'active' or 'archived'"
TOO_MANY_PROJECTS_DETAIL = "this workspace has reached its plan's project limit; upgrade to create more projects"
PROJECT_CREATE_LOCK_PREFIX = "project-create:"
