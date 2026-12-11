# Phase 12F consolidated verification

> **Phase 12G addendum (2026-12-11):** The previously pending hosted workflow completed successfully. GitHub Actions run [48848135386](https://github.com/Avenash005/vio/actions/runs/48848135386), on commit `3e6259f73e94a1094dab68ee900140646aaf4a41`, completed all six jobs: Windows and Ubuntu backend, frontend tests/build, dependency audit, secret scan, and container deployment smoke. This adds hosted CI evidence only; it does not establish public production deployment. Current final local release-review results are recorded in [PHASE12G_RELEASE_READINESS.md](PHASE12G_RELEASE_READINESS.md). The phase narrative below preserves the status as it stood at the time it was written.

**Project:** Violet Orchestrator (VIO)  
**Branch:** `phase-12/production-readiness`  
**Verification date:** 2026-12-11  
**Verdict at original report time:** **READY FOR HOSTED CI.** The frontend test issue was fixed, local regressions and audits passed, and isolated container, HTTPS, restart, backup, and restoration checks passed. Hosted status was pending when this report was authored; the Phase 12G addendum above records its successful completion.

## Overview test root cause and fix

The `/overview` route is lazy loaded by `React.lazy`. Its page imports Recharts, so a cold module load leaves the route under the “Loading dashboard page…” Suspense fallback while the test immediately waits for “System Overview.” The later navigation test passed because the lazy module had been cached by then. Authentication, API mocks, and router matching were not the cause.

The routing test now imports `OverviewPage` during test-file initialization, before Vitest's fixed per-test timeout starts. It still renders `/overview` through `AppRoutes` and keeps the original heading, GPU, and slot assertions. Production route loading remains lazy. The focused test passed twice consecutively after the final fix.

## Container, HTTPS, and runtime verification

Both production images built successfully from the current Dockerfiles. The run used Compose project `vio-phase12f-final`, synthetic credentials, a separate named data volume, disposable backup export, and a one-day self-signed test CA. TLS was terminated by an Nginx test proxy bound only to `127.0.0.1:18443`; the frontend was bound only to `127.0.0.1:18080`.

All three services became healthy. HTTPS `/health` and frontend SPA/deep-link routing passed. Unauthenticated protected REST returned 401. Login enforced Origin and issued `Secure`, `HttpOnly`, `SameSite=Strict` cookies. Cookie and bearer REST requests passed; invalid Origin and CSRF were rejected. SSE delivered its snapshot through both Nginx proxies. Logout revoked REST access and closed an active stream. The backend had no published port. Backend, frontend, and test proxy ran non-root with read-only roots, all capabilities dropped, and `no-new-privileges` enabled; only loopback ports were published.

The backend shut down with its application shutdown marker and exit code 143. After restart, the old session returned 401 and the synthetic SQLite record remained readable. No public listener or public deployment was created. Production TLS remains operator-managed as documented; the test CA was not installed in a system trust store.

## SQLite backup and restore

The synthetic record was backed up while the backend was live using SQLite's online backup API. The backup passed `PRAGMA integrity_check` and contained the expected synthetic marker. It was restored by file copy into a separate run-scoped Compose project and named volume. The restored database passed integrity and marker checks; the restored backend and frontend became healthy, and the record was returned through authenticated REST.

Workspace data remains a separate backup responsibility. The deployment guide documents volume-aware workspace archive/snapshot requirements. Historical runtime-data integrity remains **UNKNOWN**.

## Regression and audit results

| Check | Result |
| --- | --- |
| Focused Overview rendering test | **PASS** twice consecutively after the fix |
| `scripts/verify.ps1` — Python `pip check` | **PASS** — no broken requirements |
| `scripts/verify.ps1` — backend suite | **PASS** — 158 tests; one existing Starlette/httpx deprecation warning |
| `scripts/verify.ps1` — frontend suite | **PASS** — 13 tests across 5 files |
| `scripts/verify.ps1` — production frontend build | **PASS** — 2,087 modules transformed; largest chunk 395.81 kB |
| Python dependency audit | **PASS** — pip-audit 2.10.1 in a dedicated temporary venv, auditing the exact pinned `backend/requirements.lock.txt`; no known vulnerabilities |
| Fresh npm dependency audit | **PASS** — online query to `registry.npmjs.org`; zero vulnerabilities |
| Deployment workflow YAML and Bash syntax | **PASS** |
| `git diff --check` | **PASS** — line-ending conversion notices only |

The Python audit used `--disable-pip --no-deps` against the fully pinned, hash-locked file, avoiding dependency installation or resolution. The temporary audit venv was separate from `.venv`; application manifests and lockfiles were not changed. No packages were installed or upgraded in the project environment.

## Deployment CI review

The existing Windows and Ubuntu backend regressions, frontend suite/build, dependency audits, and secret scan remain in place. All workflow permissions remain read-only (`contents: read`); no deployment or publishing step was added.

The new run-scoped smoke job creates a synthetic token at runtime without printing it, a self-signed loopback TLS proxy, and disposable deployment and restore projects. It validates Compose configuration, both production image builds, health and frontend routing, auth/cookie/CSRF, REST, SSE, logout and restart revocation, graceful shutdown, SQLite online backup and restore, synthetic record integrity, port bindings, and container restrictions. Cleanup names only those projects and volumes. The workflow YAML and Bash blocks parse locally. **Hosted GitHub Actions execution is pending.**

## Runtime-data and Git safety

No real `.env` contents or credentials were read. No actual runtime databases, logs, or workspace contents were accessed or modified. Backend tests use isolated temporary roots. Docker tests mounted only run-scoped named volumes and the run-scoped synthetic backup export/certificate files. `git status` contains no runtime data, real environment file, certificates, or generated build output. Historical runtime-data integrity remains **UNKNOWN**.

No known dependency vulnerability remains in the current locked Python or npm dependency sets. No production security control was weakened. No commit, push, merge, tag, public deployment, or Phase 12G work was performed.

## Files recommended for staging

Stage these reviewed Phase 12F files; do not stage ignored `.verify-tmp` artifacts:

- `.dockerignore`
- `.github/workflows/ci.yml`
- `Dockerfile`
- `compose.yaml`
- `deploy/production.env.example`
- `backend/tests/conftest.py`
- `backend/tests/isolated_server.py`
- `backend/tests/runtime_isolation.py`
- `backend/tests/test_persistent_message_bus.py`
- `backend/tests/test_test_environment_isolation.py`
- `backend/tests/test_workstream2_resilience.py`
- `backend/tests/test_workstream4_reliability.py`
- `docs/engineering/PHASE12F2_TEST_ENVIRONMENT_ISOLATION.md`
- `docs/engineering/PHASE12F_PRODUCTION_DEPLOYMENT.md`
- `docs/engineering/PHASE12F_VERIFICATION.md`
- `docs/security/PHASE12F2_1_RUNTIME_DATA_INCIDENT.md`
- `frontend/.dockerignore`
- `frontend/Dockerfile`
- `frontend/deploy/nginx.conf`
- `frontend/src/test/componentsAndRouting.test.tsx`
- `scripts/container_smoke.py`

The working tree remains uncommitted on `phase-12/production-readiness`. Hosted CI is the remaining release verification step; stage/commit/push decisions remain with the operator.
