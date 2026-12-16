---
name: auth-layer
description: The authentication and authorization rework for core-api (principals, tenant_members, BFF session, authorize(), admin without Zitadel orgs). Use when touching app/core/auth.py, tenancy.py, tenant creation, invitations, /auth/* or /v1/me routes, roles, or Zitadel integration.
---

# Auth layer rework

Source of truth: `../planning/design/04-identity-tenancy-authz.md`, ADR-021/024/026 in `../planning/decisions/13-decisions.md`, tasks DRILLS-23/24/37/38/39 in `../planning/history/21-sprint-1-spec.md` and `../planning/history/23-sprint-2-spec.md`; current built state is `../planning/STATUS.md`. Re-read them; they change.

## State of the code vs the plan

Done (shared pool, verify-only; migration `20261018090000_shared_identity_pool.sql`): `core/auth.py` verifies
signature, issuer and audience and gets identity (`email`, `email_verified`, `name`) from the token or, when the access token lacks
them (the usual case), from Zitadel's userinfo via `get_profile_claims`, used only by `/v1/me` and tenant creation; `core/tenancy.py` resolves the tenant from
`tenant_members` on every request (`X-Tenant-Id`, optional when the user has exactly one tenant; no
membership is 404); `GET /v1/me` and `POST /v1/tenants` live in `modules/user/auth/routes.py`; the signup
saga, `signups`, the reaper and the `zitadel_oidc` secret are gone. `tenants.zitadel_org_id` is nullable and
only legacy tenants and the admin adoption path use it; the admin routes no longer read or write orgs.

Also done (2026-10-21): `core/authz/` (closed `Action` enum, one role table, `require(action)`, route x role matrix
test); `tenant_members` module (members, invitations, ownership offers, leave) and `tenants` module (read, rename,
soft delete, restore); `/v1/me` capabilities; idempotent `POST /v1/tenants`. Rules and routes: planning 04 and 05.

Done in `20261213160628_db_first_admin.sql`: `platform_admins` (read-only to the app, seeded by an operator) backs
`get_platform_admin`, with the `platform_admin` Zitadel role claim kept as break-glass so a deployment cannot lock itself
out; the admin routes read and write Postgres only (`admin_tenant_stats`, `admin_tenant_owners`, `admin_tenant_members`)
and the Zitadel org helpers are gone.

Still to do, in order:

1. Test harness with two tenants and two principals (today `tests/core/authz` fakes the pool); issuer allowlist and `realms`,
   plus MFA `amr` on the platform-admin gate.
2. `consents` ledger and Turnstile on tenant creation (Turnstile needs a secret file and a `k8s` change); the 30-day tenant purge
   after soft delete.
3. BFF endpoints (login, callback, logout, refresh, CSRF) and `sessions`: not built; the SPA uses OIDC PKCE bearer tokens
   directly, and ADR-024 is still awaiting the decision to keep or supersede it (see `../planning/STATUS.md`).

`POST /v1/tenants` replaced `POST /v1/auth/signup`, so `customer-frontend` must call it (and `/v1/me`) instead.

## Rules

- Membership is checked in Postgres on every request; tokens carry identity only.
- Missing membership is 404, wrong role on a visible resource is 403.
- Settings and secret handling: skill `config-and-secrets`. A future OIDC client secret = a new secret file, not an env var. Locally the audience comes from `CORE_ZITADEL__PROJECT_ID` (printed by `scripts/steps/zitadel-restore.sh`); prod sets `zitadel.project_id` in `prod.yaml`.
