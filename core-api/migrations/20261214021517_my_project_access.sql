-- migrate:up
-- /v1/me lists the caller's projects with the actions their role holds there, so the console can hide what the
-- API would refuse. Same visibility rule accessible_project_ids uses, which now asks this function.
CREATE FUNCTION my_project_access(p_sub text, p_tenants uuid[])
RETURNS TABLE(tenant_id uuid, project_id uuid, visibility text, default_access text, roles text[])
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = public, pg_temp AS $$
  SELECT p.tenant_id, p.id, p.visibility, p.default_access,
         COALESCE((SELECT array_agg(pm.role) FROM project_members pm
                    WHERE pm.project_id = p.id AND pm.user_sub = p_sub), '{}')
  FROM projects p
  JOIN tenant_members m ON m.tenant_id = p.tenant_id AND m.user_sub = p_sub
  WHERE p.tenant_id = ANY(p_tenants)
    AND (m.role IN ('owner', 'admin')
         OR p.visibility = 'internal'
         OR EXISTS (SELECT 1 FROM project_members pm WHERE pm.project_id = p.id AND pm.user_sub = p_sub));
$$;

REVOKE ALL ON FUNCTION my_project_access(text, uuid[]) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION my_project_access(text, uuid[]) TO core_app;

CREATE OR REPLACE FUNCTION accessible_project_ids(p_sub text, p_tenant uuid) RETURNS SETOF uuid
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = public, pg_temp AS $$
  SELECT project_id FROM my_project_access(p_sub, ARRAY[p_tenant]);
$$;

-- migrate:down
CREATE OR REPLACE FUNCTION accessible_project_ids(p_sub text, p_tenant uuid) RETURNS SETOF uuid
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = public, pg_temp AS $$
  SELECT p.id
  FROM projects p
  JOIN tenant_members m ON m.tenant_id = p.tenant_id AND m.user_sub = p_sub
  WHERE p.tenant_id = p_tenant
    AND (m.role IN ('owner', 'admin')
         OR p.visibility = 'internal'
         OR EXISTS (SELECT 1 FROM project_members pm WHERE pm.project_id = p.id AND pm.user_sub = p_sub));
$$;
DROP FUNCTION my_project_access(text, uuid[]);
