# Phase 12F.2 — Environment Verification and Authentication Test Isolation

**Repository:** Violet Orchestrator
**Branch:** `phase-12/production-readiness`
**Baseline:** `6144dea`
**Scope:** pytest-only environment isolation; no production authentication or dependency changes.

## Root cause

`backend/tests/conftest.py` already constructed its `test_settings` fixture with `EnvSettings(_env_file=None)`. That did not isolate applications created by tests: `create_app()` independently defaulted to `CredentialResolver(EnvSettings())`, and `EnvSettings` in `backend/app/core/config.py` loads both the current-directory `.env` and the repository-root `.env`. The module-level `app = create_app()` in `backend/app/main.py` also runs during test-module import. Live-Uvicorn tests started a separate interpreter importing that global app, outside the pytest fixture process.

Consequently an operator token loaded from local configuration was used by middleware even though test settings said auth was not required. Ordinary tests that made unauthenticated requests then got HTTP 401. Authentication-specific tests were not the source of these failures: they explicitly passed `EnvSettings(_env_file=None)` and synthetic credentials.

The default app also constructs a SQLite store at import time. Isolating only each test's explicit fixture paths therefore was insufficient: module-import and implicit `build_app_settings` paths needed safe temporary roots too.

## Isolation strategy

- A `pytest_sessionstart` hook disables dotenv loading on the test process's `EnvSettings` class before test modules are imported and removes all VIO/provider environment fields before application import. It configures the module-level app with a unique OS temporary workspace, log directory, and SQLite path.
- An autouse per-test fixture clears VIO/provider settings and sets implicit workspace, log, and database paths below that test's `tmp_path`. Explicit settings in tests still take precedence. `monkeypatch` restores values at test teardown.
- Live-server regressions now launch `backend/tests/isolated_server.py`. That module disables dotenv loading before importing `app.main`; its child inherits only per-test temporary storage paths. Thus the subprocess app cannot use checkout-local credentials or the repository runtime database.
- Authentication tests still construct production-mode settings with synthetic operator tokens and HTTPS origins. The production fail-closed checks and unauthorized REST/SSE assertions remain active.
- Regression tests cover local dotenv exclusion, inherited credential isolation, per-case override behavior, temporary module-app storage paths, and temporary implicit settings paths.

No production source files or dependency manifests were changed.

## Environment recovery evidence

| Check | Result |
| --- | --- |
| Python | 3.12.10 at `D:\orch\.venv\Scripts\python.exe` |
| pip | 25.0.1 |
| pytest | 9.0.3 |
| pytest-asyncio | 1.5.0 |
| HTTPX / HTTPCore | 0.29.0 / 1.0.9 |
| `python -m pip check` | No broken requirements found |
| Hash-lock check | `python -m pip install --dry-run --no-index --require-hashes -r backend\requirements.lock.txt` exited 0. Windows correctly skipped the Linux-only uvloop marker. No package was installed. |
| Docker/Compose | Sandbox Docker access was denied, but the elevated local Docker client reached Docker Desktop 4.47.0 / Engine 28.4.0 (`linux/amd64`); Compose is v2.39.4-desktop.1. No VIO image was built or deployed. |

## Verification results

The full backend run was launched directly from `D:\orch` while the parent process was seeded with synthetic `VIOLET_API_TOKEN`, `VIOLET_ENV=production`, and `OPENAI_API_KEY` values. The pytest bootstrap cleared them before application/test collection. No actual credential values or `.env` contents were read or printed.

| Command/check | Result |
| --- | --- |
| `D:\orch\.venv\Scripts\python.exe -m pytest backend\tests -q --basetemp .verify-tmp\phase12f2-backend-complete -p no:cacheprovider` | **157 passed**, one existing Starlette/httpx TestClient deprecation warning. This includes the new isolation tests and the original 152-test suite. |
| `... pytest backend\tests\test_mcp_network_security.py -q ...` | **36 passed** |
| `... pytest backend\tests\test_authentication.py -q ...` | **5 passed**; unauthorized requests and production cookie/auth behavior remain tested with synthetic credentials. |
| `... pytest backend\tests\test_ws5_security_hardening.py backend\tests\test_workspace_path_portability.py -q ...` | **15 passed** |
| `... pytest backend\tests\test_test_environment_isolation.py -q ...` | **5 passed** |
| `D:\orch\scripts\verify.ps1` | **Passed**: pip check, **157 backend tests**, **13 frontend tests**, and production build. |
| From `frontend\`: `npm test` | **13 passed** across 5 files. |
| From `frontend\`: `npm run build` | Passed; largest emitted JavaScript chunk 395.81 kB. |
| `git diff --check` | Passed after final edits. |

## Runtime-data incident and containment

An early full-suite attempt ran before temporary defaults were added for implicit settings builders. During that attempt the ignored checkout file `data/violet_orchestrator.db` reported a modification time of **2026-12-09 08:31:01 UTC**. It is not possible to establish from captured pre-run metadata whether this file existed before the test run. The file contents were not opened, deleted, or restored. The existing `logs/orchestrator.log` also reported a modification time of **08:25:39 UTC**; its contents were not inspected.

After the complete isolation changes, the same database metadata remained at **08:31:01 UTC** through targeted tests, the final 157-test run, and `scripts/verify.ps1`. The module-app path regression confirms new app-import storage roots are under the OS temporary directory, and implicit settings paths are under per-test `tmp_path`. No workspace files were deleted or restored. No further test run should use checkout defaults; the autouse fixture now supplies temporary paths.

Because an earlier run touched the checkout's ignored runtime database/log path and no pre-run backup or timestamp was captured, this report does not claim that the runtime data was untouched. No recovery action was attempted.

## Files changed

- Modified `backend/tests/conftest.py` to isolate dotenv, inherited config, module-app paths, and per-test implicit storage paths.
- Added `backend/tests/isolated_server.py` for clean live-Uvicorn subprocess imports.
- Added `backend/tests/test_test_environment_isolation.py` for dotenv, credential, per-test storage, and module-app path regressions.
- Updated the three live-Uvicorn regression modules to use the isolated app import and their existing temporary DB/workspace/log directories.
- Created this report. The eight pre-existing uncommitted Phase 12F deployment files were preserved.

## Remaining limitations

- The one existing Starlette/httpx TestClient deprecation warning remains unrelated.
- The offline hash-lock dry run confirmed the locked requirements and installed versions without downloading packages; it did not re-fetch package archives to compare their bytes with PyPI hashes.
- The checkout runtime database/log metadata was affected during an early test attempt, as disclosed above; recovery was not attempted because no baseline snapshot was captured and the user prohibited runtime-data modification.
- No dependency or vulnerability audit was run for this phase; environment and lock consistency checks passed locally.
- No VIO container build, startup, or deployment test was run, per scope.
