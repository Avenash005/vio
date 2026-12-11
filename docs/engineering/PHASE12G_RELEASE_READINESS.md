# Phase 12G — Final Release Readiness

**Project:** Violet Orchestrator (VIO)  
**Organization:** Violet Star  
**Branch:** `phase-12/production-readiness`  
**Reviewed baseline:** `3e6259f73e94a1094dab68ee900140646aaf4a41`  
**Verdict:** **READY FOR RELEASE REVIEW**

This is a documentation and release-metadata review. No application architecture or security policy was changed. No commit, push, merge, tag, public deployment, or release was performed.

## Release version recommendation

Recommend **`0.7.0`** for the first official GitHub release. The repository's active metadata identified the older `0.6.0` / Phase 6 dashboard milestone despite later implemented milestones for persistence, reliability, review, security, CI, and deployment packaging. `0.7.0` conveys a substantial pre-1.0 release while leaving room for operational maturity work. A `1.0.0` claim would overstate evidence: the system is single-operator, public deployment is unverified, and historical runtime-data integrity remains unknown. No tag has been created.

The version and current phase metadata were aligned to `0.7.0` and Phase 12 in active settings, frontend package metadata/demo fallback, dashboard version fallback, and MCP client identification. Historical phase reports and audit records were not rewritten.

## Architecture summary

VIO is a single-process FastAPI service paired with a React/TypeScript dashboard served by Nginx. YAML files configure agents, model providers, and policy. A model gateway/router coordinates local and cloud inference; a bounded five-slot scheduler dispatches specialized agents and tools; Git worktrees isolate repository tasks; SQLite stores projects, conversations, tasks, approvals, messages, and execution records. Server-sent events carry live status to the dashboard. In Compose, the backend is private and single-worker, while only the frontend binds to loopback for an operator-managed TLS proxy. Database, workspace, and application log files persist in a named volume.

## Security assessment

The documented controls remain in place: production/non-loopback startup fails closed without a non-empty operator token and HTTPS public origin; browser sessions use protected cookies with Origin/CSRF enforcement and are process-local; cookie sessions are invalidated on restart. Sensitive tool actions use permission checks, approvals, and audit logging. GitHub writes remain disabled by default. MCP HTTP transport validates and pins public destinations and rejects redirects/proxies under the Phase 12B policy. Agent workspace path and subprocess boundaries have dedicated regression coverage. Production containers run non-root with read-only roots, dropped capabilities, and no privilege escalation; backend port is not published.

This assessment is repository evidence, not a penetration test or certification. VIO uses a shared single-operator token rather than per-user RBAC. TLS termination, host firewall/egress rules, secret storage, log retention, backups, and host administration remain operator responsibilities. Container base images are tag-pinned rather than digest-pinned, and the Debian Git package is not snapshot-pinned.

## Hosted Phase 12F CI verification

The complete `VIO CI` workflow passed on 2026-12-11:

- **Workflow run ID:** `48848135386` ([run](https://github.com/Avenash005/vio/actions/runs/48848135386))
- **Commit SHA:** `3e6259f73e94a1094dab68ee900140646aaf4a41`
- **Result:** completed, success; all six jobs succeeded
- **Jobs:** Backend (`ubuntu-24.04`), Backend (`windows-latest`), Frontend tests and production build, dependency vulnerability audit, secret scan, and container build/deployment smoke.
- The container smoke job used synthetic inputs and tested image builds, isolated startup, health, routing, authentication, and cleanup. It is not evidence of a public production deployment.

This record was checked against GitHub Actions run metadata. Earlier Phase 12E run `48241309488` remains documented in its historical security report and is not the Phase 12F run.

## Local verification

| Check | Result |
| --- | --- |
| `scripts/verify.ps1` | **PASS** — completed with pip check, backend, frontend, and build stages |
| Backend regression suite | **PASS** — 158 tests; one existing Starlette/httpx deprecation warning |
| Frontend tests | **PASS** — 13 tests across 5 files |
| Production frontend build | **PASS** — 2,087 modules transformed; largest chunk 395.81 kB |
| `git diff --check` | **PASS** after final edits |

The repository verification script uses the required `.venv\Scripts\python.exe`, gives pytest a unique temporary base directory, and removes only that run-scoped temporary directory. No runtime database, logs, workspace contents, actual credentials, or `.env` contents are in scope for this report.

## Audit findings and release notes

- The README's Phase 6 label and API-first inventory did not reflect current architecture, security setup, Docker use, backup/restore, or operations. It has been replaced with a maintained overview and links to detailed runbooks.
- Frontend README and `.env.example` contained stale planning/Phase 1 wording; active references were corrected. Historical phase material remains historical.
- Active product version metadata was stale at `0.6.0`; it is aligned to recommended `0.7.0`. There are no existing Git tags in the local repository.
- No release-blocking unfinished feature was found in the scoped production path. Product integrations remain configuration-dependent; public deployment, high availability, and multi-user tenancy are not implemented/verified.

### Release notes

Phase 12 completed persistent messaging and recovery behavior, model routing resilience, deep code review and evidence pipelines, SQLite/SSE/dashboard performance work, authentication and MCP hardening, cross-platform path/dependency fixes, test environment isolation, CI audits, and hardened Docker/Compose deployment plus synthetic backup/restore verification. See [CHANGELOG.md](../../CHANGELOG.md) and the Phase 12A–12F engineering/security reports for detailed history.

## Remaining risks and responsibilities

- **Historical runtime-data integrity: UNKNOWN.** Earlier test activity had no pre-incident database baseline. Later isolation and unchanged hashes/metadata support non-interference only for observed intervals; independent writers could not be ruled out. No database, logs, or workspace contents were inspected or changed for this review.
- **Public production deployment is not verified.** CI container smoke is synthetic and loopback/test-proxy scoped. Operators must configure a trusted TLS terminator, DNS, firewall/egress controls, secret injection, health monitoring, and incident response.
- **Single operator / process:** shared token, no per-user RBAC, process-local sessions, single backend process, SQLite on a local single-host volume. No HA/replica or network-filesystem guarantee.
- **Operational data:** operators must rotate and protect credentials, arrange log rotation/retention, take off-host database and workspace backups, and test recovery. Database rollback across schema migrations may require restoring a pre-upgrade backup.
- **Supply chain reproducibility:** Docker base tags can move and OS package inputs are not fully snapshot-pinned. Dependency sets have passed the current recorded audits; audits should be refreshed before release if manifests change or advisories update.
- **Provider/MCP/repository setup:** integrations require operator credentials and configuration. The packaged application image is not a Git repository; repository worktree tasks require a repository mounted/populated under persistent workspace storage.

## Files changed

- `README.md` — current architecture, capabilities, installation, auth, deployment, backups, limitations, and verification links.
- `CHANGELOG.md` — prepared 0.7.0 release notes.
- `docs/engineering/PHASE12G_RELEASE_READINESS.md` — this report.
- `config/settings.yaml`, `frontend/package.json`, `frontend/package-lock.json`, `frontend/src/services/demoData.ts`, `frontend/src/layouts/DashboardLayout.tsx`, `backend/app/tools/mcp.py` — active release version/phase metadata.
- `docs/engineering/PHASE12F_VERIFICATION.md`, `docs/engineering/PHASE12F_PRODUCTION_DEPLOYMENT.md` — add hosted-run resolution and point current evidence to this review.
- `frontend/README.md`, `.env.example` — corrected outdated active guidance.
- `backend/tests/test_api.py` — updated the health endpoint phase assertion to active Phase 12 metadata.
- `frontend/src/test/commandSpace.test.tsx` — aligned health response fixture with active version/phase metadata.

## Release commands for operator review

After reviewing and approving the prepared changes, a suggested sequence is:

```powershell
git diff --check
git status --short
git diff
git add README.md CHANGELOG.md .env.example config/settings.yaml backend/app/tools/mcp.py backend/tests/test_api.py frontend/README.md frontend/package.json frontend/package-lock.json frontend/src/layouts/DashboardLayout.tsx frontend/src/services/demoData.ts frontend/src/test/commandSpace.test.tsx docs/engineering/PHASE12F_VERIFICATION.md docs/engineering/PHASE12F_PRODUCTION_DEPLOYMENT.md docs/engineering/PHASE12G_RELEASE_READINESS.md
git commit -m "docs(release): prepare VIO 0.7.0 release review"
git push origin phase-12/production-readiness
# After merge/release approval only:
git tag -a v0.7.0 -m "VIO 0.7.0"
git push origin v0.7.0
```

These are recommendations only; no Git command that mutates history or publishes a release was run.

## Decisions made without explicit authorization

- Selected `0.7.0` as the release recommendation because current `0.6.0` metadata was stale and a pre-1.0 version better reflects remaining operational limits.
- Updated active metadata to version `0.7.0` and Phase 12 to remove drift, while preserving historical documents and the Phase 12A–12F evidence.
- Described deployment and integrations as operator-managed/configuration-dependent; did not claim production availability or historical data integrity.
