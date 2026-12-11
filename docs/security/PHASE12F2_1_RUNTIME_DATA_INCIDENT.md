# Phase 12F.2.1 — Runtime-Data Incident Containment

**Repository:** Violet Orchestrator  
**Branch:** `phase-12/production-readiness`  
**Scope:** preserve runtime evidence and prove test bootstrap non-interference; no runtime recovery or production security changes.

## Incident and containment verdict

An early pre-fix test execution initialized application code while checkout-local runtime configuration was available. The earlier Phase 12F.2 report documented a database modification timestamp of 2026-12-09 08:31:01 UTC and a log timestamp of 08:25:39 UTC, but did not have pre-run evidence to establish whether the database existed or what its state was before that execution. This phase preserves the present evidence and adds an isolated synthetic-checkout regression. It does not attempt to repair or restore runtime data.

**Containment verdict:** PASS for test-path containment during this phase's verification.  
**Historical data integrity:** **UNKNOWN**. Current hashes and metadata do not establish historical contents or integrity.

## Evidence captured

No database rows, log lines, workspace names or contents, or actual `.env` values were read. Hashes were computed for the exact database and log files only. The workspace was assessed using aggregate metadata, without printing file names.

| Path | Observation at initial capture in this phase (UTC) |
| --- | --- |
| `data/violet_orchestrator.db` | Exists; 339,968 bytes; modified 2026-12-09 08:31:01.1475199; SHA-256 `C90CBC67B259CAABF9E9CF2809015FBED63D72A028911E0CC5643B33D1B55362` |
| `data/violet_orchestrator.db-wal` | Absent |
| `data/violet_orchestrator.db-shm` | Absent |
| `data/violet_orchestrator.db-journal` | Absent |
| `logs/orchestrator.log` | Exists; 238,123 bytes; modified 2026-12-09 08:25:39.9711217; SHA-256 `0711547619A5994ACEFD1ADAD915D0FDFCEED56960C75CF1F91B5778B9AB7339` |
| `logs/` | 2 files, 0 subdirectories, 238,194 aggregate bytes; directory modified 2026-12-05 16:58:11.3729879 |
| `workspace/` | 3,253 files, 2,995 directories, 136,656,628 aggregate bytes; root modified 2026-12-08 15:20:13.0220542; newest file modified 2026-12-08 15:20:47.0835150 |

Configured defaults in `backend/app/core/config.py` resolve workspace and log paths below the repository root and the default SQLite database at `data/violet_orchestrator.db`. The current shell had no `VIOLET_DB_PATH`, `VIOLET_LOG_DIR`, or `VIOLET_WORKSPACE_DIR` overrides. This is not evidence about settings loaded from the uninspected `.env` file.

The initial process check in this phase returned no matching Python/Uvicorn/VIO process and no listener result for port 8000. After verification, four Python processes were visible (two using machine Python and two using a virtual environment in a different checkout); no process was stopped. Windows denied WMI command-line inventory, so their exact workloads and relationship to runtime paths cannot be established. No listener result for port 8000 was reported. Independent writers therefore cannot be ruled out for the entire verification interval. Do not attribute metadata changes to tests without corroborating process evidence.

## Root cause and isolation review

`EnvSettings` normally reads both a current-directory `.env` and the repository-root `.env` (`backend/app/core/config.py`). `create_app()` may independently construct `CredentialResolver(EnvSettings())`, and `backend/app/main.py` constructs a module-level application during import. That application initializes storage and logging. A test fixture that only passes isolated settings to its own app factory cannot protect this module-level app. A live-Uvicorn subprocess also does not inherit pytest fixtures unless its import and environment are explicitly controlled.

Phase 12F.2 addressed these paths in test infrastructure:

- `pytest_sessionstart` disables dotenv loading before test modules import the application, clears inherited VIO/provider variables, and directs module-level initialization to a unique temporary runtime root.
- An autouse fixture clears workstation settings and supplies per-test workspace, log, and database locations under `tmp_path`; `monkeypatch` restores process environment at teardown.
- `backend/tests/isolated_server.py` disables dotenv before importing the app in live-server subprocesses, while tests pass temporary storage paths.
- Authentication tests continue supplying synthetic credentials and asserting unauthorized access rejection, session/cookie behavior, and production fail-closed behavior; test bootstrap does not globally disable authentication in those test-specific applications.

The new `tests.runtime_isolation.isolated_test_environment` helper centralizes explicit paths for synthetic subprocess tests. The synthetic-checkout regression builds marker `.env`, SQLite, WAL/SHM, log, and workspace files under `tmp_path`; it imports and initializes the app from that simulated checkout with a clean child environment, then compares SHA-256 snapshots of all synthetic checkout files. The app-created DB and log are required to appear under the separate temporary runtime root. No real checkout runtime path is passed as test data.

Fixture state is process-scoped at session start and per-test environment changes use pytest `monkeypatch`. The suite is run serially by the repository verification script. A pre-existing live-server test uses a fixed local port; concurrent/xdist execution could collide, and xdist is not enabled by the documented workflow.

## Regression and verification evidence

The non-interference regression passed locally:

```text
D:\orch\.venv\Scripts\python.exe -m pytest backend\tests\test_test_environment_isolation.py -q --basetemp .verify-tmp\phase12f21-isolation -p no:cacheprovider
6 passed in 2.02s
```

After this run, database and log sizes, timestamps, and hashes matched the initial capture exactly; the three SQLite sidecars remained absent. Workspace file/directory counts, aggregate bytes, root timestamp, and newest-file timestamp also matched. This supports non-interference for this regression interval only; it does not establish pre-incident integrity. Process inventory after the full verification showed four Python processes, with executables in machine Python and a separate checkout; WMI command-line inspection was denied. They were not stopped and their workloads cannot be independently confirmed.

Verification completed:

| Command/check | Result |
| --- | --- |
| `D:\orch\.venv\Scripts\python.exe -m pytest backend\tests\test_test_environment_isolation.py -q --basetemp .verify-tmp\phase12f21-isolation -p no:cacheprovider` | **6 passed** |
| `D:\orch\.venv\Scripts\python.exe -m pytest backend\tests -q --basetemp .verify-tmp\phase12f21-backend-complete -p no:cacheprovider` | **158 passed**, 1 existing Starlette/httpx TestClient deprecation warning |
| Targeted MCP, authentication, workspace path/security, and isolation files | **62 passed**, 1 same warning |
| `D:\orch\scripts\verify.ps1` | **Passed**: pip check, **158 backend tests**, **13 frontend tests**, and production build (largest JS chunk 395.81 kB) |
| `git diff --check` | **Passed**; Git emitted line-ending conversion notices for existing modified Python test files |

After all verification, DB and log metadata/hashes exactly matched the initial capture. Sidecars remained absent. Workspace aggregate counts, bytes, root mtime, and newest-file mtime also matched. `scripts/verify.ps1` generated a change to `frontend/tsconfig.tsbuildinfo`; because that file was clean in the initial working-tree status, its tracked contents were restored byte-for-byte from `HEAD`. Four Python processes were visible after verification, with executable paths pointing to machine Python and a separate checkout; WMI command-line inspection was denied. They were not stopped, and their exact workloads cannot be confirmed. No checkout runtime metadata change was observed during our before/after comparisons, but independent writers cannot be ruled out throughout the interval.

No Docker builds, dependency operations, or external service access occurred.

## Recovery recommendation and residual risk

Any recovery should be an operator-approved operation. Before considering restoration, the operator should preserve a copy/snapshot of the current database, sidecars if they appear, log, and required workspace data; identify a trusted backup and the intended recovery point; then approve a separate recovery plan. This audit did not inspect or modify runtime content and makes no claim that historical data was intact or that restoration is necessary.

Residual risks include the unknown pre-incident database state, possible independent application writes during verification, Windows process inventory restrictions, and fixed-port collision if tests are run concurrently. No changes were made to production authentication, authorization, or storage behavior.
