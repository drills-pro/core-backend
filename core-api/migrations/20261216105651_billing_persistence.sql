-- migrate:up
-- Billing state, Stripe links, monthly meter ledger and idempotent Stripe event log (planning/design/14, ADR-034).
CREATE TABLE tenant_billing (
  tenant_id               uuid PRIMARY KEY REFERENCES tenants(id),
  state                   text NOT NULL CHECK (state IN ('free', 'active', 'past_due')),
  stripe_customer_id      text UNIQUE,
  stripe_subscription_id  text,
  last_event_created      timestamptz,
  created_at              timestamptz NOT NULL DEFAULT now(),
  updated_at              timestamptz NOT NULL DEFAULT now()
);
ALTER TABLE tenant_billing ENABLE ROW LEVEL SECURITY;
CREATE POLICY tenant_billing_tenant_isolation ON tenant_billing
  USING (tenant_id = current_setting('app.tenant_id', true)::uuid);
GRANT SELECT, INSERT, UPDATE ON tenant_billing TO core_app;

CREATE TABLE billing_meter_ledger (
  tenant_id              uuid NOT NULL REFERENCES tenants(id),
  meter                  text NOT NULL CHECK (meter IN ('train_gpu_seconds', 'storage_gb_days', 'inference_cu_seconds', 'predictions')),
  period_start           date NOT NULL CHECK (EXTRACT(DAY FROM period_start) = 1),
  quantity               numeric NOT NULL CHECK (quantity >= 0),
  status                 text NOT NULL CHECK (status IN ('pending', 'reported', 'failed')),
  stripe_idempotency_key text NOT NULL,
  reported_at            timestamptz,
  last_error             text,
  created_at             timestamptz NOT NULL DEFAULT now(),
  updated_at             timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (tenant_id, meter, period_start)
);
CREATE INDEX billing_meter_ledger_status_idx ON billing_meter_ledger(status) WHERE status <> 'reported';
ALTER TABLE billing_meter_ledger ENABLE ROW LEVEL SECURITY;
CREATE POLICY billing_meter_ledger_tenant_isolation ON billing_meter_ledger
  USING (tenant_id = current_setting('app.tenant_id', true)::uuid);
GRANT SELECT, INSERT, UPDATE ON billing_meter_ledger TO core_app;

CREATE TABLE billing_events (
  event_id                text PRIMARY KEY,
  tenant_id               uuid NOT NULL REFERENCES tenants(id),
  event_type              text NOT NULL CHECK (event_type IN (
                            'checkout.session.completed', 'customer.subscription.updated', 'customer.subscription.deleted',
                            'invoice.paid', 'invoice.payment_failed')),
  state                   text NOT NULL CHECK (state IN ('free', 'active', 'past_due')),
  stripe_customer_id      text,
  stripe_subscription_id  text,
  event_created_at        timestamptz NOT NULL,
  payload                 jsonb NOT NULL DEFAULT '{}'::jsonb,
  received_at             timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX billing_events_tenant_created_idx ON billing_events(tenant_id, event_created_at DESC);
ALTER TABLE billing_events ENABLE ROW LEVEL SECURITY;
CREATE POLICY billing_events_tenant_isolation ON billing_events
  USING (tenant_id = current_setting('app.tenant_id', true)::uuid);
GRANT SELECT, INSERT ON billing_events TO core_app;

-- migrate:down
DROP TABLE billing_events;
DROP TABLE billing_meter_ledger;
DROP TABLE tenant_billing;
