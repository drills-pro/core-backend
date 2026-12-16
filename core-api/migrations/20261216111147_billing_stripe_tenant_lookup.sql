-- migrate:up
CREATE FUNCTION billing_tenant_for_stripe(p_customer text, p_subscription text) RETURNS uuid
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = public, pg_temp AS $$
  SELECT tenant_id
  FROM tenant_billing
  WHERE (p_customer IS NOT NULL AND stripe_customer_id = p_customer)
     OR (p_subscription IS NOT NULL AND stripe_subscription_id = p_subscription)
  ORDER BY (stripe_customer_id = p_customer) DESC NULLS LAST
  LIMIT 1
$$;

REVOKE ALL ON FUNCTION billing_tenant_for_stripe(text, text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION billing_tenant_for_stripe(text, text) TO core_app;

-- migrate:down
DROP FUNCTION billing_tenant_for_stripe(text, text);
