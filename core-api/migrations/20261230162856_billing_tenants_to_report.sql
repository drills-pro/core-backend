-- migrate:up
-- Tenants whose meter usage is billed: a paying (active or past-due) account with a Stripe customer. Across tenants, so
-- SECURITY DEFINER like the other cross-tenant reads; it returns ids only, and the reporter then works per tenant.
CREATE FUNCTION billing_tenants_to_report()
RETURNS TABLE(tenant_id uuid)
LANGUAGE sql SECURITY DEFINER SET search_path = public, pg_temp AS $$
  SELECT b.tenant_id
  FROM tenant_billing b
  WHERE b.state IN ('active', 'past_due') AND b.stripe_customer_id IS NOT NULL
  ORDER BY b.tenant_id;
$$;
REVOKE ALL ON FUNCTION billing_tenants_to_report() FROM PUBLIC;
GRANT EXECUTE ON FUNCTION billing_tenants_to_report() TO core_app;

-- migrate:down
DROP FUNCTION billing_tenants_to_report();
