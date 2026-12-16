-- migrate:up
-- Legal document versions and the append-only consent ledger (planning/design/18).
CREATE TABLE legal_documents (
  id           uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  kind         text NOT NULL CHECK (kind IN ('terms', 'privacy')),
  version      text NOT NULL,
  effective_at timestamptz NOT NULL,
  url          text NOT NULL,
  sha256       text,
  created_at   timestamptz NOT NULL DEFAULT now(),
  UNIQUE (kind, version)
);
CREATE INDEX legal_documents_current_idx ON legal_documents(kind, effective_at DESC);
GRANT SELECT ON legal_documents TO core_app;

INSERT INTO legal_documents (kind, version, effective_at, url)
VALUES
  ('terms', '2026-12-16', now(), '/legal/terms'),
  ('privacy', '2026-12-16', now(), '/legal/privacy')
ON CONFLICT (kind, version) DO NOTHING;

CREATE TABLE consents (
  tenant_id  uuid NOT NULL REFERENCES tenants(id),
  user_sub   text NOT NULL,
  kind       text NOT NULL CHECK (kind IN ('terms', 'privacy')),
  version    text NOT NULL,
  accepted_at timestamptz NOT NULL DEFAULT now(),
  source     text NOT NULL CHECK (source IN ('tenant_creation', 'reconsent')),
  PRIMARY KEY (tenant_id, user_sub, kind, version)
);
CREATE INDEX consents_tenant_user_idx ON consents(tenant_id, user_sub);
ALTER TABLE consents ENABLE ROW LEVEL SECURITY;
CREATE POLICY consents_tenant_isolation ON consents
  USING (tenant_id = current_setting('app.tenant_id', true)::uuid);
-- Append-only ledger: runtime may read and append, never update or delete.
GRANT SELECT, INSERT ON consents TO core_app;

-- migrate:down
DROP TABLE consents;
DROP TABLE legal_documents;
