-- migrate:up
-- member_active is a tenant-level usage event (planning/design/14): no project, one row per member per UTC day.
ALTER TABLE usage_events DROP CONSTRAINT usage_events_resource_type_check;
ALTER TABLE usage_events ADD CONSTRAINT usage_events_resource_type_check
  CHECK (resource_type IN ('training', 'storage_dataset', 'storage_model', 'inference', 'member_active'));
ALTER TABLE usage_events ALTER COLUMN project_id DROP NOT NULL;
ALTER TABLE usage_events ADD COLUMN principal text;
ALTER TABLE usage_events ADD CONSTRAINT usage_events_member_active_check
  CHECK ((resource_type = 'member_active') = (principal IS NOT NULL));
CREATE INDEX usage_events_member_active_idx
  ON usage_events (tenant_id, occurred_at DESC, principal) WHERE resource_type = 'member_active';

-- migrate:down
DROP INDEX usage_events_member_active_idx;
DELETE FROM usage_events WHERE resource_type = 'member_active';
ALTER TABLE usage_events DROP CONSTRAINT usage_events_member_active_check;
ALTER TABLE usage_events DROP COLUMN principal;
ALTER TABLE usage_events ALTER COLUMN project_id SET NOT NULL;
ALTER TABLE usage_events DROP CONSTRAINT usage_events_resource_type_check;
ALTER TABLE usage_events ADD CONSTRAINT usage_events_resource_type_check
  CHECK (resource_type IN ('training', 'storage_dataset', 'storage_model', 'inference'));
