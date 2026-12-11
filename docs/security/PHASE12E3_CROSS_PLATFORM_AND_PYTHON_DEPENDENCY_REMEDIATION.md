# Phase 12E.3 — Cross-platform Security and Python Dependency Remediation

**Project:** Violet Orchestrator (VIO)

**Branch baseline:** `phase-12/production-readiness`, commit `1fb6375`

**Local platform:** Windows, Python 3.12.10, Node.js 22.18.0

**Scope:** Workspace path authorization and the pytest test dependency only

## Workspace path finding

The failing CI test sent `workspace_path="C:/Windows/System32"` and expected HTTP 403. On POSIX, `pathlib.Path` does not treat a Windows drive path as absolute: `Path("C:/Windows/System32").resolve()` interprets it relative to the process working directory. If the checkout is the configured project root, the resolved path appears under an allowed root and the route returned HTTP 201. This was an application security defect as well as a non-portable test assumption.

The review endpoint permits a supplied workspace only when its resolved path is within either `settings.workspace_dir` or `settings.project_root`. It now checks Windows drive/UNC syntax before native resolution on POSIX and POSIX-rooted syntax before native resolution on Windows. Windows drive-relative paths are rejected as ambiguous. Native paths still go through `Path.resolve()` and the existing containment check, which rejects outside destinations and resolves symlink targets before authorizing them. No boundary was broadened.

The integration test uses an isolated temporary project root with copied configuration files. Its unauthorized sibling workspace is outside both that root and its configured workspace, even when pytest's base temp is inside the checkout. It checks a sibling destination, a traversal expression, Windows absolute path syntax, POSIX absolute syntax, and a symlink escape when the host permits creating a directory symlink. A dedicated parameterized test simulates POSIX and Windows parsing independently of the host OS, including drive-relative and UNC inputs.

## Python advisory and dependency change

The hosted audit identified **pytest 8.4.2**, advisory **PYSEC-2026-1845** (CVE-2025-71176 / GHSA-6w46-j5rx-g56g), affecting pytest versions through 9.0.2 on Unix. The unsafe `/tmp/pytest-of-{user}` handling could allow local denial of service or privilege impact. The advisory database identifies 9.0.3 as fixed; pytest 9.0.3 release notes list the temporary-directory security fix. See the [OSV advisory record](https://osv.dev/vulnerability/PYSEC-2026-1845) and [pytest 9.0.3 release notes](https://docs.pytest.org/en/stable/announce/release-9.0.3.html).

The existing `pytest-asyncio` 0.26.0 requires `pytest<9`, so upgrading pytest alone would break dependency compatibility. The selected minimum compatible versions are:

| Package | Before | After | Reason |
| --- | --- | --- | --- |
| pytest | 8.4.2 (`>=8.3,<9`) | 9.0.3 (`>=9.0.3,<10`) | First reported fixed release for PYSEC-2026-1845. |
| pytest-asyncio | 0.26.0 (`>=0.24,<1`) | 1.5.0 (`>=1.5,<2`) | Existing 0.26.0 excludes pytest 9; 1.5.0 supports pytest `>=8.4`. |

Pytest 9.0.3 and pytest-asyncio 1.5.0 were installed in `D:\orch\.venv` from official PyPI. A dry-run confirmed their dependencies were already satisfied; no unrelated locked runtime packages were upgraded. `pip-tools` 7.5.1 was temporarily installed in the same isolated environment to generate hashes, then the lock was reviewed and reduced to the two targeted package updates. The temporary lock-generation tool and its packages were removed from `.venv` after use. `pip-audit` 2.10.1 was installed into a temporary target directory and did not alter `.venv` or the project lock.

The lock retains HTTPX 0.29.0 and HTTPCore 1.0.9 and keeps the existing Linux x86_64-only uvloop pin/hash. Because lock compilation ran on Windows, the platform-conditional uvloop entry was explicitly retained from the verified baseline; Windows hash-lock dry-run confirmed the new lock is accepted. A Linux clean install remains pending hosted CI.

## Verification evidence

Commands were executed locally; no AI provider or live application service was contacted.

| Check | Result |
| --- | --- |
| `D:\orch\.venv\Scripts\python.exe -m pytest backend\tests\test_workspace_path_portability.py backend\tests\test_deep_code_reviewer.py::test_scheduler_qa_remediation_and_api_integration -q --basetemp .verify-tmp\phase12e3-focused -p no:cacheprovider` | 10 passed, including the path helper matrix and the HTTP integration path cases. |
| `D:\orch\.venv\Scripts\python.exe -m pytest backend\tests -q --basetemp .verify-tmp\phase12e3-backend -p no:cacheprovider` | 152 passed. The increase from the 143-test baseline is nine new path syntax cases. |
| `D:\orch\.venv\Scripts\python.exe -m pytest backend\tests\test_mcp_network_security.py -q --basetemp .verify-tmp\phase12e3-mcp -p no:cacheprovider` | 36 passed. |
| `D:\orch\.venv\Scripts\python.exe -m pytest backend\tests\test_authentication.py -q --basetemp .verify-tmp\phase12e3-auth -p no:cacheprovider` | 5 passed. |
| `D:\orch\.venv\Scripts\python.exe -m pip check` | No broken requirements found. |
| `D:\orch\.venv\Scripts\python.exe -m pip install --dry-run --require-hashes -r backend\requirements.lock.txt --index-url https://pypi.org/simple` | Exit 0; hash-locked requirements resolved. Windows correctly ignored the Linux-only uvloop marker. |
| CI-pinned pip-audit 2.10.1 against `backend/requirements.lock.txt` | No known vulnerabilities found. |
| `npm audit --registry=https://registry.npmjs.org/ --cache D:\orch\.verify-tmp\npm-cache` | Found 0 vulnerabilities. |
| `npm test` | Final complete run: 5 files, 13 tests passed. |
| `npm run build` | Exit 0; Vite production build succeeded. |
| `D:\orch\scripts\verify.ps1` | Exit 0; pip check, 152 backend tests, 13 frontend tests, and production build all passed. |
| `git diff --check` | Passed. |

One initial concurrent frontend run had a single timeout waiting for lazy Overview content; that test passed by itself, and the complete frontend suite passed on the subsequent run and again in `scripts/verify.ps1`. The transient is recorded here rather than omitted.

## Platform and remaining limitations

Windows path behavior and both path grammars were verified locally. No local Linux execution environment was usable: WSL distro enumeration returned access denied and Docker's local daemon was unavailable. Therefore Linux execution is **pending hosted Ubuntu CI**, not claimed as locally verified. The existing Starlette/httpx TestClient deprecation warning remains unrelated to this remediation.

The pytest advisory concerns local multi-user Unix temporary-directory behavior; it is fixed in the locked pytest release. As with all dependency audits, future advisory database changes require rerunning `pip-audit` and `npm audit` in CI.
