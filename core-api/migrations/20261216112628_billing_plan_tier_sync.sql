-- migrate:up
CREATE FUNCTION billing_sync_plan_tier(p_tenant uuid, p_state text) RETURNS void
LANGUAGE sql SECURITY DEFINER SET search_path = public, pg_temp AS $$
  UPDATE tenants
  SET plan_tier = CASE p_state WHEN 'active' THEN 'pro' WHEN 'free' THEN 'free' END
  WHERE id = p_tenant
    AND ((p_state = 'active' AND plan_tier = 'free')
      OR (p_state = 'free' AND plan_tier = 'pro'))
$$;

REVOKE ALL ON FUNCTION billing_sync_plan_tier(uuid, text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION billing_sync_plan_tier(uuid, text) TO core_app;

-- migrate:down
DROP FUNCTION billing_sync_plan_tier(uuid, text);
