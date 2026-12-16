---
name: k8s-contract
description: Keep core-backend and the k8s repo in sync. Use when a change touches config/prod.yaml, secret file names or keys, the Dockerfile, the port, health endpoints or probes, egress to other services, database names or roles, or the deploy workflow that pins the image.
---

# k8s contract

The interface is `docs/runtime-contract.md`. The `k8s` repo is a sibling directory (`../k8s`) and a push to its `main` deploys to production.

## When this applies

| Change here | Matching change in `../k8s` |
|---|---|
| New or changed prod setting, including a service hostname | `config/prod.yaml` here only; if a hostname changes in `../k8s`, change it in `prod.yaml` in the same piece of work |
| New or renamed secret / key | seed it in `bootstrap/04-vault-seed-secrets.sh`; injector template picks it up |
| New dependency the backend calls | narrow allow rule in the target's NetworkPolicy (`apps/<app>/app/networkpolicy.yaml` or `apps/platform-base/platform/networkpolicy.yaml`) |
| New port, probe path, hostname | `apps/backend/app/deployment.yaml`; hostname also `apps/backend/app/ingress.yaml` (`Certificate` + `IngressRoute`); port changes also `apps/backend/app/canary.yaml` |
| New Postgres role or database | `apps/backend/db/`, `apps/platform-base/vault-roles/config/` (skill `postgres-setup` in that repo) |
| Image name or CI change | `.github/workflows/docker-publish.yml` deploy job pins the digest inline in `../k8s` with `K8S_REPO_PAT`; GitHub does not resolve cross-repo reusable `uses:` calls |

## Rules

- Write the k8s change as a diff or description and let the user apply it; do not edit or push `../k8s` unprompted.
- Land the image and the manifest together when the image needs a new env var or secret (for example a new secret file); otherwise the pod fails to start. Say which order is safe.
- Validate on that side before pushing: `kubectl kustomize clusters/homelab` and every changed Flux path build cleanly, plus `scripts/lint.sh` (see `../k8s/CLAUDE.md`). Rollouts and canaries: skill `canary-rollout` in that repo.
