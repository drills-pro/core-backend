"""Starting a training run: validate the dataset version, stage the data and the spec, record the run, submit the job.

No pooled connection is held across a gateway call (see app.integrations.data_plane).
The run id is chosen up front and the Ray submission id derives from it, so a job whose submit answer was lost
can still be stopped; the row is written before the submit, so the gateway can check it owns the run.
"""
import logging
import uuid
from decimal import Decimal
from functools import partial
from http import HTTPStatus


from app.core import audit, job_packages, plan_limits, presets, task_types
from app.core.authz import AuthzContext
from app.core.enums import JobPackageName, PlanTier, TaskType
from app.core.idempotency import LOCK_TENANT_SQL, Cap, check_cap, insert_once, replay
from app.core.job_packages import JobPackage, task_package_name
from app.core.problem import Problem, not_found
from app.core.task_types import TaskInfo
from app.core.tenant_conn import TenantConn
from app.integrations import data_plane, job_lifecycle
from app.modules.user.datasets import get_version_source
from app.modules.user.projects import get_task_type
from app.modules.user.training import events_service, service, train_spec
from app.modules.user.training.persist import TRAINING
from app.modules.user.training.constants import (
    AuditAction,
    EntityType,
    INFLIGHT_STATUSES,
    QUOTA_EXHAUSTED_DETAIL,
    SECONDS_PER_MINUTE,
    START_FAILED_DETAIL,
    TOO_MANY_RUNS_DETAIL,
    TRAINING_LOCK_PREFIX,
    ProblemCode,
)
from app.modules.user.training.schemas import TrainingRun, TrainingRunCreate
from app.modules.user.usage import UsageResource, UsageUnit

logger = logging.getLogger(__name__)

_BY_KEY = "SELECT * FROM training_runs WHERE project_id = $1 AND idempotency_key = $2"
_INFLIGHT_COUNT = "SELECT count(*) FROM training_runs WHERE tenant_id = $1 AND status = ANY($2)"
_INFLIGHT_STATUSES = [str(s) for s in INFLIGHT_STATUSES]
_GPU_SECONDS_USED = (
    "SELECT COALESCE(SUM(quantity), 0) FROM usage_events "
    "WHERE tenant_id = $1 AND resource_type = $2 AND unit = $3 "
    "AND occurred_at >= date_trunc('month', now() AT TIME ZONE 'UTC') AT TIME ZONE 'UTC' "
    "AND occurred_at < (date_trunc('month', now() AT TIME ZONE 'UTC') + interval '1 month') AT TIME ZONE 'UTC'"
)
# GPU seconds an in-flight run may still use, at its full runtime allowance: not settled yet, so not in usage_events.
_GPU_SECONDS_RESERVED = (
    "SELECT COALESCE(SUM((spec->'resources'->>'max_runtime_s')::numeric * (spec->'resources'->>'gpu')::numeric), 0) "
    "FROM training_runs WHERE tenant_id = $1 AND status = ANY($2::text[]) "
    "AND created_at >= date_trunc('month', now() AT TIME ZONE 'UTC') AT TIME ZONE 'UTC'"
)
_CAP = Cap(TRAINING_LOCK_PREFIX, _INFLIGHT_COUNT, plan_limits.max_training_runs, ProblemCode.TOO_MANY_RUNS, TOO_MANY_RUNS_DETAIL)
_INSERT = (
    "INSERT INTO training_runs (id, tenant_id, project_id, idempotency_key, ray_job_id, mlflow_run_id, dataset_ref, "
    "config, dataset_id, dataset_version, dataset_version_id, task, preset, spec, package_sha256, events_token_hash, bundle_sha256) "
    "VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13, $14, $15, $16, $17) "
    "ON CONFLICT (project_id, idempotency_key) DO NOTHING RETURNING *"
)


async def _task_of(conn, project_task: str | None, body: TrainingRunCreate) -> TaskInfo:
    if project_task is None:
        raise Problem(HTTPStatus.UNPROCESSABLE_ENTITY, ProblemCode.TASK_TYPE_MISSING, "this project has no task type, so it cannot train")
    task = TaskType(project_task)
    info = await task_types.require_supported(conn, task)
    if not info.trainable:
        raise Problem(HTTPStatus.UNPROCESSABLE_ENTITY, ProblemCode.TASK_NOT_TRAINABLE, f"task type '{task}' cannot be trained yet")
    if body.task_type is not None and body.task_type != task:
        raise Problem(HTTPStatus.UNPROCESSABLE_ENTITY, ProblemCode.TASK_TYPE_MISMATCH, f"this project's task type is '{task}'")
    return info


async def _bundle_of(conn, info: TaskInfo) -> JobPackage | None:
    """The stable bundle that trains the task, as the promotion that wrote its row recorded it; None for a row from before bundles."""
    return None if info.bundle_sha256 is None else await job_packages.get(conn, task_package_name(info.slug), info.bundle_sha256)


def _same_request(row, body: TrainingRunCreate) -> bool:
    return (
        row["dataset_version_id"] == body.dataset_version_id
        and row["preset"] == body.preset
        # the rest was the preset's default then; a key the task ignores (no bundle) was not stored and is not compared
        and all(row["config"].get(k, v) == v for k, v in body.hyperparameters.model_dump(exclude_none=True).items())
        and row["spec"]["payload"]["seed"] == body.seed
    )


def _replay(row, body: TrainingRunCreate) -> TrainingRun:
    return TrainingRun.model_validate(dict(replay(row, lambda r: _same_request(r, body), ProblemCode.IDEMPOTENCY_MISMATCH)))


async def _admit_gpu(conn, tenant_id: str, spec):
    """Clamp a free workspace's run to the GPU minutes left this calendar month; zero credit is 402 quota_exhausted.
    Runs on CPU-only presets spend no GPU credit and are not capped. Pro and enterprise skip the free allowance."""
    plan = await plan_limits.for_tenant(conn, tenant_id)
    gpu = Decimal(str(spec.resources.gpu))
    if plan is None or plan.plan_tier is not PlanTier.FREE or gpu <= 0:
        return spec
    included = Decimal(plan.gpu_minutes.included_gpu_minutes_per_month * SECONDS_PER_MINUTE)
    used = Decimal(str(await conn.fetchval(_GPU_SECONDS_USED, tenant_id, UsageResource.TRAINING, UsageUnit.GPU_SECONDS)))
    used += Decimal(str(await conn.fetchval(_GPU_SECONDS_RESERVED, tenant_id, _INFLIGHT_STATUSES)))
    allowed_s = int((included - used) / gpu)
    if allowed_s < 1:
        raise Problem(HTTPStatus.PAYMENT_REQUIRED, ProblemCode.QUOTA_EXHAUSTED, QUOTA_EXHAUSTED_DETAIL)
    max_runtime_s = min(spec.resources.max_runtime_s, allowed_s)
    if max_runtime_s == spec.resources.max_runtime_s:
        return spec
    return spec.model_copy(update={"resources": spec.resources.model_copy(update={"max_runtime_s": max_runtime_s})})


async def _fail_unstarted(ctx: AuthzContext, run_id: uuid.UUID, mlflow_run_id: str, project_id: uuid.UUID) -> None:
    """The job never started: end the run as failed so it stops counting against the quota. If this fails too,
    the reconciler fails the run when Ray still has no job for it at its deadline."""
    try:
        await service.fail_unstarted(ctx.tenant_id, run_id, mlflow_run_id, project_id)
    except Exception:  # noqa: BLE001 - best effort, see above
        logger.exception("could not close training run %s after a failed start", run_id)


async def create_run(ctx: AuthzContext, project_id: uuid.UUID, body: TrainingRunCreate, idempotency_key: str) -> TrainingRun:
    tenant_id = ctx.tenant_id
    async with TenantConn(tenant_id) as conn:
        existing = await conn.fetchrow(_BY_KEY, project_id, idempotency_key)
        if existing is not None:
            return _replay(existing, body)
        info = await _task_of(conn, await get_task_type(conn, project_id), body)
        task = info.slug
        version = await get_version_source(conn, project_id, body.dataset_version_id)
        if version is None:  # another project's or tenant's version is indistinguishable from a missing one
            raise not_found()
        preset = await presets.get(conn, task, body.preset)
        if preset is None or not preset.enabled:
            raise Problem(HTTPStatus.UNPROCESSABLE_ENTITY, ProblemCode.UNKNOWN_PRESET, f"task type '{task}' has no preset '{body.preset}'")
        bundle = await _bundle_of(conn, info)
        hyperparameters = (train_spec.bundle_hyperparameters(preset, body.hyperparameters, bundle.manifest) if bundle
                           else train_spec.resolve_hyperparameters(preset, body.hyperparameters))
        await check_cap(conn, _CAP, tenant_id, _INFLIGHT_STATUSES)  # cheap early answer; the one that counts is under the lock below

    run_id = uuid.uuid4()
    token = events_service.mint(run_id)  # the secret goes to the job's environment, its hash to the row, neither to the spec
    try:
        package = await data_plane.resolve_stable_package(JobPackageName.RAY_TRAINING)  # pinned: the run keeps it whatever is promoted later
        requirements = job_packages.merged_requirements(package, *([bundle] if bundle else []))  # one helper for the run and the smoke
        started = await data_plane.start_run(tenant_id, str(project_id), str(version.dataset_id), str(body.dataset_version_id))
        spec = await train_spec.build(tenant_id, project_id, run_id, version.dataset_id, info, body, preset, hyperparameters,
                                      token and token.reporting, bundle and (package.sha256, bundle.sha256), requirements)
    except Exception as e:
        raise job_lifecycle.start_failed(e, ProblemCode.START_FAILED, START_FAILED_DETAIL, f"training run {run_id}")

    async with TenantConn(tenant_id) as conn:
        # One lock covers the idempotent replay, the concurrency cap, the GPU allowance and the insert: a retry whose
        # winner already landed replays instead of being refused at the cap, and concurrent creates cannot over-admit.
        await conn.fetchval(LOCK_TENANT_SQL, f"{TRAINING_LOCK_PREFIX}{tenant_id}")
        existing = await conn.fetchrow(_BY_KEY, project_id, idempotency_key)
        if existing is not None:
            return _replay(existing, body)
        await check_cap(conn, _CAP, tenant_id, _INFLIGHT_STATUSES)
        spec = await _admit_gpu(conn, tenant_id, spec)
        row, created = await insert_once(
            conn, _INSERT,
            (run_id, tenant_id, project_id, idempotency_key, spec.job_id, started.run_id, str(body.dataset_version_id),
             spec.payload.model_dump(mode="json")["hyperparameters"], version.dataset_id, version.lakefs_commit, body.dataset_version_id,
             task, preset.name, spec.model_dump(mode="json"), package.sha256, token and token.hash, bundle and bundle.sha256),
            _BY_KEY, (project_id, idempotency_key),
        )
        if not created:  # lost a race with the same key: that one is the run
            return _replay(row, body)
        await audit.record_for(conn, ctx, project_id, AuditAction.CREATE, EntityType.TRAINING_RUN, run_id)
        await job_lifecycle.emit(conn, TRAINING, tenant_id, project_id, run_id, row["status"])

    await job_lifecycle.start(  # on failure: stop the job (Ray may have accepted it), then fail the run
        partial(data_plane.submit_train, tenant_id, str(project_id), str(run_id), spec, package.sha256, token and token.secret,
                bundle_name=bundle and bundle.name, requirements=requirements), spec.job_id,
        partial(_fail_unstarted, ctx, run_id, started.run_id, project_id),
        ProblemCode.START_FAILED, START_FAILED_DETAIL, f"training run {run_id}",
    )
    return TrainingRun.model_validate(dict(row))
