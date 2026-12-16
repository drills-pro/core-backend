-- migrate:up
-- Plan entitlements from planning/14 and ADR-034: how many projects and seats a tier may have, and how many GPU-minutes
-- of training a tier includes per calendar month (free 100, metered tiers 0). The values live per tier so the admin
-- plan-limits route can change them without a deploy; free keeps one project and one owner seat.
ALTER TABLE plan_limits
  ADD COLUMN projects jsonb NOT NULL DEFAULT '{"max_projects_per_tenant": 1}'::jsonb
    CHECK (jsonb_typeof(projects) = 'object'),
  ADD COLUMN seats jsonb NOT NULL DEFAULT '{"max_seats_per_tenant": 1}'::jsonb
    CHECK (jsonb_typeof(seats) = 'object'),
  ADD COLUMN gpu_minutes jsonb NOT NULL DEFAULT '{"included_gpu_minutes_per_month": 0}'::jsonb
    CHECK (jsonb_typeof(gpu_minutes) = 'object');

UPDATE plan_limits SET projects = '{"max_projects_per_tenant": 1}'::jsonb,
  seats = '{"max_seats_per_tenant": 1}'::jsonb,
  gpu_minutes = '{"included_gpu_minutes_per_month": 100}'::jsonb WHERE plan_tier = 'free';
UPDATE plan_limits SET projects = '{"max_projects_per_tenant": 20}'::jsonb,
  seats = '{"max_seats_per_tenant": 25}'::jsonb,
  gpu_minutes = '{"included_gpu_minutes_per_month": 0}'::jsonb WHERE plan_tier = 'pro';
UPDATE plan_limits SET projects = '{"max_projects_per_tenant": 200}'::jsonb,
  seats = '{"max_seats_per_tenant": 250}'::jsonb,
  gpu_minutes = '{"included_gpu_minutes_per_month": 0}'::jsonb WHERE plan_tier IN ('enterprise', 'internal');

-- Idempotent project creates: a retry with the same key returns the original project instead of consuming another slot.
ALTER TABLE projects ADD COLUMN idempotency_key text;
CREATE UNIQUE INDEX projects_tenant_idempotency_key_idx ON projects(tenant_id, idempotency_key)
  WHERE idempotency_key IS NOT NULL;

-- migrate:down
DROP INDEX projects_tenant_idempotency_key_idx;
ALTER TABLE projects DROP COLUMN idempotency_key;
ALTER TABLE plan_limits
  DROP COLUMN gpu_minutes,
  DROP COLUMN seats,
  DROP COLUMN projects;
