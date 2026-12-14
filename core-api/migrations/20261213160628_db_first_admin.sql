-- migrate:up
-- Platform operators become a Postgres fact: Zitadel authenticates them, this
-- table decides who may cross tenants. A `platform_admin` claim is still
-- accepted as break-glass, so a deployment cannot lock itself out before its
-- first row is seeded.
CREATE TABLE platform_admins (
  user_sub   text PRIMARY KEY,
  note       text,
  created_at timestamptz NOT NULL DEFAULT now()
);

-- Read-only for the app: rows are seeded by an operator (psql or a bootstrap
-- script), never by an API that would have to authorize itself first.
--   INSERT INTO platform_admins (user_sub, note) VALUES ('<zitadel subject>', 'ops');
GRANT SELECT ON platform_admins TO core_app;

-- tenant_members is RLS-protected, so the back-office's owner lookup cannot be
-- a plain SELECT under the operator connection: SECURITY DEFINER is the same
-- route admin_tenant_members takes. principals has no RLS; the LATERAL keeps
-- one row per subject even if the same subject were seen under two issuers.
CREATE OR REPLACE FUNCTION admin_tenant_owners(p_tenant_ids uuid[])
RETURNS TABLE(
  tenant_id uuid,
  user_id text,
  display_name text,
  email text,
  joined_at timestamptz
)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = public, pg_temp AS $$
  SELECT tm.tenant_id, tm.user_sub, p.display_name, p.email, tm.created_at
  FROM tenant_members tm
  LEFT JOIN LATERAL (
    SELECT display_name, email
    FROM principals
    WHERE sub = tm.user_sub
    ORDER BY last_seen_at DESC
    LIMIT 1
  ) p ON true
  WHERE tm.tenant_id = ANY(p_tenant_ids) AND tm.role = 'owner'
  ORDER BY tm.tenant_id, tm.created_at;
$$;

REVOKE ALL ON FUNCTION admin_tenant_owners(uuid[]) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION admin_tenant_owners(uuid[]) TO core_app;

-- migrate:down

DROP FUNCTION IF EXISTS admin_tenant_owners(uuid[]);
DROP TABLE IF EXISTS platform_admins;
