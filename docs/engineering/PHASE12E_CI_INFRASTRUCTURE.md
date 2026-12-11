# Phase 12E — CI Infrastructure and Dependency Reliability

## CI architecture

`.github/workflows/ci.yml` runs on pushes and pull requests targeting `main` or `phase-12/**`, and supports manual `workflow_dispatch`. It does not use `pull_request_target`, deployment credentials, write permissions, or deployment jobs. The workflow grants only `contents: read`, has bounded job timeouts, and cancels superseded runs for the same ref.

Backend tests run on Windows and Ubuntu 24.04 with Python 3.12.10. Ubuntu is pinned because GitHub moved `ubuntu-latest` to 26.04, where Python 3.12.10 is unavailable. The official `actions/python-versions` manifest contains the exact `python-3.12.10-linux-24.04-x64.tar.gz` artifact, so setup-python can install the pinned version on that runner. This runs the workspace and path isolation suite on Windows while also exercising the supported POSIX implementation. MCP network security and authentication regression files are explicit required steps in addition to the complete test suite. Pytest uses runner temporary directories and disables its cache provider. Frontend tests and the production build run on Ubuntu with Node.js 22.18.0, `npm ci`, and the committed `frontend/package-lock.json`.

The workflow runs for pull requests without any repository secrets. It does not call live AI providers. MCP security tests use mocked HTTP transports and DNS resolvers. Secret scanning traverses checked-out Git history in a pinned TruffleHog container and disables credential verification calls. Dependency audits submit package/version metadata to public vulnerability sources (PyPI advisory data and the npm registry); no repository source or credentials are sent to those services. The Python audit and hosted workflow have not been run locally; the npm audit result is recorded below.

All third-party actions use full commit references; the secret scanner image uses an immutable container digest. The workflow uses no artifacts or external result uploads.

## Supported environments and dependency strategy

- Python: 3.12.10, recorded in `.python-version`; local commands must use `D:\orch\.venv\Scripts\python.exe`.
- Node.js: 22.18.0, recorded in `.nvmrc`.
- Backend dependency input: `backend/requirements.txt` retains the existing compatible ranges and includes runtime plus test dependencies.
- Backend reproducible install: `python -m pip install --require-hashes -r backend/requirements.lock.txt`; `python -m pip check` verifies installed consistency.
- Frontend reproducible install: run `npm ci` from `frontend/`, using the committed v3 lockfile.

The backend lock was resolved from the current project venv’s installed distribution set and the existing requirements, preserving the verified package versions. It pins and hashes direct and transitive dependencies. Versions include FastAPI 0.165.2, Starlette 1.10.0, HTTPX 0.29.0, HTTPCore 1.0.9, pytest 8.4.2, and pytest-asyncio 0.26.0. The lock has a Linux-only uvloop 0.22.1 entry because the `uvicorn[standard]` extra includes uvloop on non-Windows; its x86_64 manylinux wheel hash was obtained from the official PyPI download. Windows x86_64 and Ubuntu 24.04 x86_64 are the CI targets; the conditional uvloop hash is scoped to Linux x86_64.

The current `.venv` did not contain pip. With authorization, its bundled pip 25.0.1 was bootstrapped using `ensurepip`; no application dependencies in `.venv` were installed or upgraded. `pip-tools` 7.7.0 and its support packages were installed only in a disposable `.verify-tmp/lockenv` used for lock generation and are not project dependencies. The lock was constrained to the exact installed project dependency versions. No unrelated global Python was used.

## Repeatable local verification

From `D:\orch`, run:

```powershell
.\scripts\verify.ps1
```

The script validates Python 3.12.10, runs `pip check`, the complete backend test suite with an isolated pytest temporary directory, all frontend tests, and the production build. It returns a nonzero status on failures and removes only its unique temporary directory under the ignored `.verify-tmp/` folder. It does not install packages, access `.env`, contact AI providers, or use the runtime database intentionally.

Equivalent CI steps:

```text
python -m pip install --require-hashes -r backend/requirements.lock.txt
python -m pip check
python -m pytest backend/tests -q --basetemp <runner-temp>/vio-pytest -p no:cacheprovider
python -m pytest backend/tests/test_mcp_network_security.py -q --basetemp <runner-temp>/vio-mcp-pytest -p no:cacheprovider
python -m pytest backend/tests/test_authentication.py -q --basetemp <runner-temp>/vio-auth-pytest -p no:cacheprovider
cd frontend && npm ci && npm test && npm run build
```

## Security checks and permissions

- `pip-audit` 2.10.1 audits the locked Python dependency graph against the Python advisory source. The scanner is installed only in the ephemeral CI runner, not the project environment.
- `npm audit` checks all locked production and development dependencies. Findings fail the audit job at any reported severity.
- TruffleHog scans Git history with `--no-verification`; it does not attempt to validate detected credentials against providers.
- MCP destination pinning, DNS result validation, redirects, and proxy behavior are covered by `backend/tests/test_mcp_network_security.py` and run in both backend OS jobs.
- Authentication, REST/SSE access controls and revocation are covered by `backend/tests/test_authentication.py` and run in both backend OS jobs.
- CI runs untrusted pull request code only in isolated, read-only jobs without secrets. There is no automatic deployment.

## Dependency and MCP upgrade procedure

For an approved backend dependency change:

1. Update `backend/requirements.txt` intentionally.
2. Regenerate `backend/requirements.lock.txt` with a reviewed pip-tools release on Python 3.12.10, using the current lock as the version constraint when preserving versions is intended, and include hashes for all supported target environments.
3. Ensure conditional packages such as uvloop cover the supported OS/architecture markers and artifact hashes.
4. Review every lock diff and run `pip check`, the full backend suite on Windows and Linux, and the targeted MCP/authentication suites.
5. Confirm HTTPX and HTTPCore remain compatible with `backend/app/tools/mcp.py`’s internal network-backend pinning hook. The hook deliberately fails closed if the interface changes. Run the complete MCP network security tests before accepting any HTTPX/HTTPCore update; do not loosen SSRF or DNS rebinding assertions.

The currently verified pair is HTTPX 0.29.0 and HTTPCore 1.0.9. Their ranges in `backend/requirements.txt` are broad; the hash lock enforces the verified pair in CI. A dependency update should narrow or otherwise explicitly document the intended tested pair as part of that update.

## Known limitations

- A GitHub-hosted workflow has not run as part of this work. Action execution, hosted runner cache behavior, the container secret scan, and both remote audit data sources remain pending in GitHub Actions.
- Phase 12E.2 resolved the five npm audit entries with React Router 7 and Vitest 5; the local full-tree `npm audit` then reported zero vulnerabilities. Phase 12E.3 ran the CI-pinned pip-audit 2.10.1 against the backend lock and found no known vulnerabilities after pytest remediation. These are local audit results; hosted CI must rerun both sources against the resulting branch. Advisory results can change as vulnerability databases change.
- The backend lock was resolved on Windows. Its Linux x86_64 uvloop entry is hash-pinned, but a clean Ubuntu installation has not been executed locally; hosted CI must verify that install.
- Starlette 1.10.0 emits a deprecation warning for the legacy `httpx` TestClient path and recommends `httpx2`. No compatibility change was made because `httpx2` is not an existing dependency and a narrow safe migration has not been validated. The warning does not fail tests.
- `pip-tools` is a lock-generation tool, not a runtime/test dependency. Lock regeneration tooling is intentionally not installed into the working project venv.

## Phase 12E.1 hosted CI remediation

- Backend and Python audit jobs use `ubuntu-24.04`; frontend and secret-scan runner settings are unchanged. Python 3.12.10 remains pinned.
- `frontend/package-lock.json` now places picomatch 4.0.7 at the root for Vite's fdir peer and picomatch 2.3.2 under only the three packages that require v2. `package.json` constraints and all other locked package versions were preserved.
- The secret-redaction test loads `config/agents.yaml` using the existing `project_root` fixture rather than assuming a local `D:/orch` checkout.

## Phase 12E.3 cross-platform and Python dependency remediation

- The Deep Code Reviewer API now rejects foreign-platform drive-qualified paths before native path resolution, then retains the existing resolved-root check for traversal and symlink escapes.
- The API regression uses a temporary project root and a sibling unauthorized directory. Cross-platform path syntax cases cover Windows drive/UNC inputs, POSIX absolute paths, and drive-relative paths; the integration test also covers traversal and symlink destinations where supported.
- `pytest` is fixed at 9.0.3 or newer and below 10; `pytest-asyncio` is 1.5.0 or newer and below 2 to support pytest 9. The hash lock changes only these two package versions and hashes. HTTPX 0.29.0 and HTTPCore 1.0.9 remain unchanged. The Linux-only uvloop lock marker is preserved.
- Windows local verification passed 152 backend tests, 36 MCP network security tests, 5 authentication tests, 13 frontend tests, and the production build. Linux execution was unavailable locally (WSL distro enumeration denied; Docker daemon unavailable); hosted Ubuntu CI remains required to verify Linux behavior.
