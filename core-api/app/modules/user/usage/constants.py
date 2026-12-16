"""Named values for usage events."""
from enum import StrEnum


class UsageResource(StrEnum):
    """Mirrors the usage_events.resource_type CHECK."""

    TRAINING = "training"
    STORAGE_DATASET = "storage_dataset"
    STORAGE_MODEL = "storage_model"
    INFERENCE = "inference"
    MEMBER_ACTIVE = "member_active"


class UsageUnit(StrEnum):
    GPU_SECONDS = "gpu_seconds"
    REQUESTS = "requests"
    BYTES = "bytes"
    MEMBER_DAYS = "member_days"
    GB_DAYS = "gb_days"
    CU_SECONDS = "cu_seconds"
