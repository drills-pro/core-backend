"""Free-plan GPU-minute admission at the boundary on real Postgres: metered usage in the current UTC month, clamp and 402."""
import json
import uuid

import pytest

from app.core.enums import PlanTier
from app.core.problem import Problem
from app.integrations.job_spec import Resources, TrainSpec
from app.modules.user.training import create_service
from app.modules.user.training.constants import ProblemCode


def _spec(gpu=1.0, max_runtime_s=14400):
    return TrainSpec.model_construct(
        job_id="train-x", tenant_id=uuid.uuid4(), resources=Resources(cpu=1, memory_bytes=1, gpu=gpu, max_runtime_s=max_runtime_s),
    )


def test_free_admission_clamps_then_refuses_at_zero_and_skips_cpu_and_pro_runs(two_tenants):
    t = two_tenants

    async def go():
        await t.conn.set_type_codec("jsonb", encoder=json.dumps, decoder=json.loads, schema="pg_catalog")
        # The seed row wrote one GPU second this month, so free (100 min = 6000 s) has 5999 s left.
        async with t.as_tenant(t.a) as conn:
            clamped = await create_service._admit_gpu(conn, str(t.a), _spec())
            assert clamped.resources.max_runtime_s == 5999
            await conn.execute(
                "INSERT INTO usage_events (tenant_id, project_id, resource_type, quantity, unit, occurred_at, source_ref, pricing_version) "
                "VALUES ($1, NULL, 'training', 5999, 'gpu_seconds', now(), 'extra', 'v1')", t.a
            )
            with pytest.raises(Problem) as err:
                await create_service._admit_gpu(conn, str(t.a), _spec())
            assert (err.value.status_code, err.value.code) == (402, ProblemCode.QUOTA_EXHAUSTED)
            cpu = await create_service._admit_gpu(conn, str(t.a), _spec(gpu=0))
            assert cpu.resources.max_runtime_s == 14400
        await t.conn.execute("UPDATE tenants SET plan_tier = $2 WHERE id = $1", t.a, PlanTier.PRO)
        async with t.as_tenant(t.a) as conn:
            pro = await create_service._admit_gpu(conn, str(t.a), _spec())
            assert pro.resources.max_runtime_s == 14400
        # Tenant b is still free and has its own allowance.
        async with t.as_tenant(t.b) as conn:
            other = await create_service._admit_gpu(conn, str(t.b), _spec())
            assert other.resources.max_runtime_s == 5999

    t.run(go())
