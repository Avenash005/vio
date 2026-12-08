# Phase 12E.2 — Frontend Dependency Security Remediation

**Project:** Violet Orchestrator (VIO)  
**Scope:** Frontend dependency remediation only  
**Verification runtime:** Node.js 22.18.0, npm 10.9.3

## Summary

The initial full-tree npm audit reported five vulnerable package entries: two moderate, one high, and two critical. The findings comprised eight distinct GHSA advisories because some affected packages had multiple advisories and npm also reported their direct parent packages. The production router was upgraded from React Router 6.30.6 to 7.18.7, and development test tooling from Vitest 3.2.7 to 5.1.2. The lockfile was regenerated with npm against `https://registry.npmjs.org/`. No `overrides`, audit exceptions, or backend dependency changes were added.

The final `npm audit` and clean `npm ci` each reported **0 vulnerabilities**. Vitest 5 requires Vite `^6.4.0 || ^7.0.0 || ^8.0.0`; the existing Vite 6.4.6 satisfies that requirement, so Vite was not upgraded.

## Initial findings

Versions are from the pre-remediation lockfile. React Router was a production dependency. Vitest, `@vitest/mocker`, and Tinypool were development-only dependencies and are not shipped in the production frontend bundle.

| Package entry | Installed | npm severity / affected range | Advisory evidence | Use and remediation |
| --- | --- | --- | --- | --- |
| `react-router-dom` (direct), via `react-router` | 6.30.6 | Moderate; `6.0.0-alpha.0` through `7.17.0` per npm audit | Four React Router advisories below | Production SPA dependency. Upgrade to 7.18.7. |
| `react-router` (transitive) | 6.30.6 | High; `6.0.0` through `7.18.2` | Four React Router advisories below | Production route matching/navigation dependency. Upgrade through `react-router-dom` to 7.18.7. |
| `vitest` (direct dev dependency) | 3.2.7 | Critical; `0.0.95` through `4.1.10` | GHSA-82fw-gwwq-j7x9 and Tinypool advisories below | Tests only; upgrade to 5.1.2. |
| `@vitest/mocker` (transitive dev dependency) | 3.2.7 | Moderate; `<=4.1.11` | GHSA-82fw-gwwq-j7x9; GHSA-qxg6-89mg-rqv8 | Vitest mock support, not runtime application code; fixed through Vitest 5.1.2. |
| `tinypool` (transitive dev dependency) | 1.1.1 | Critical; `<=2.1.1` | GHSA-5gmw-xhrv-c9v3; GHSA-85c8-ppgw-ccpr | Vitest worker pool, not runtime application code; removed from the new Vitest dependency tree. |

Distinct advisory ranges and descriptions reported by npm:

| GHSA | Vulnerable range | Finding |
| --- | --- | --- |
| [GHSA-wrjc-x8rr-h8h6](https://github.com/advisories/GHSA-wrjc-x8rr-h8h6) | `react-router >=6.0.0 <7.18.0` | Open redirect via backslash in `<Link>` and `useNavigate`. |
| [GHSA-337j-9hxr-rhxg](https://github.com/advisories/GHSA-337j-9hxr-rhxg) | `react-router >=6.4.0 <7.18.0` | Constructor injection in SSR hydration `deserializeErrors()`. |
| [GHSA-7m2v-44vx-v55w](https://github.com/advisories/GHSA-7m2v-44vx-v55w) | `react-router >=6.4.0 <7.18.3` | Tab-character normalization bypass in redirects. |
| [GHSA-x8j4-g9rr-8j87](https://github.com/advisories/GHSA-x8j4-g9rr-8j87) | `react-router >=6.0.0 <7.18.3` | Polynomial-time ReDoS in `matchPath`/`matchRoutes`. |
| [GHSA-82fw-gwwq-j7x9](https://github.com/advisories/GHSA-82fw-gwwq-j7x9) | `@vitest/mocker >=2.1.0 <4.1.11` | Path traversal/arbitrary file read via redirect mocks. |
| [GHSA-qxg6-89mg-rqv8](https://github.com/advisories/GHSA-qxg6-89mg-rqv8) | `@vitest/mocker >=2.1.0-beta.7 <4.1.12` | Code injection through unauthenticated manual mock registration. |
| [GHSA-5gmw-xhrv-c9v3](https://github.com/advisories/GHSA-5gmw-xhrv-c9v3) | Tinypool `<=2.1.0` | Prototype-pollution gadget in worker options can lead to RCE. |
| [GHSA-85c8-ppgw-ccpr](https://github.com/advisories/GHSA-85c8-ppgw-ccpr) | Tinypool `<2.1.2` | Prototype-pollution gadget in run options can lead to RCE. |

Reachability is package-specific. VIO uses React Router in a client-side declarative SPA (`BrowserRouter`, `Routes`, `Navigate`, `NavLink`, `Outlet`, and hooks). There is no server-side rendering or SSR hydration path, so the SSR advisory's vulnerable operation is not used by this application. Route matching is invoked on browser navigation and the URL path is user-controlled; the route-matching DoS advisory therefore warranted remediation even though VIO defines static route patterns. VIO's current navigation uses application routes, rather than accepting arbitrary external redirect targets. The router's redirect flaws were still addressed because the vulnerable production dependency exposes those behaviors. Vitest and its worker/mocking dependencies are developer/test execution code; those advisories matter when running tests, but are not included in the production app bundle.

## Migration and compatibility

- `react-router-dom`: `^6.29.0` → `^7.18.7`; lock resolved `react-router-dom` and `react-router` to 7.18.7.
- `vitest`: `^3.0.7` → `^5.1.2`; lock resolved Vitest and `@vitest/mocker` to 5.1.2. The vulnerable Tinypool dependency is no longer present.
- React and React DOM remain 18.3.1. React Router 7 supports React 18+ peers; the app retains the v6-compatible declarative APIs. The official [v6-to-v7 upgrade guide](https://reactrouter.com/upgrading/v6) describes this compatibility path.
- Node.js is 22.18.0. Vitest 5.1.2 declares Node `^22.12.0 || ^24.0.0 || >=26.0.0`, so the configured Node runtime satisfies it.
- Existing Vite remains 6.4.6 (declared range remains `^6.1.1`). Vitest 5's Vite peer range includes Vite 6.4+.
- No application source or test changes were needed. Existing authentication, route, demo-mode, lazy-page, SSE authentication/cleanup, and browser navigation regression tests passed with the upgraded libraries.

The lockfile also records package changes required by the new router and Vitest dependency graphs. The pre-existing Phase 12E.1 nested `picomatch@2.3.2` entries and root `picomatch@4.0.7` are preserved.

## Verification evidence

All commands below were run locally on Node.js 22.18.0/npm 10.9.3. Registry access was limited to the official npm registry for lock resolution, audit, and package installation. No live application service or AI provider was contacted.

| Command | Result |
| --- | --- |
| `npm audit --prefix frontend --registry=https://registry.npmjs.org/ --cache D:\orch\.verify-tmp\npm-cache` | Exit 0; found 0 vulnerabilities. |
| `npm ci --prefix .verify-tmp\phase12e2-frontend --registry=https://registry.npmjs.org/` | Exit 0; 256 packages installed, 257 audited, 0 vulnerabilities. Clean isolated source copy. |
| `npm ci --registry=https://registry.npmjs.org/ --cache D:\orch\.verify-tmp\npm-cache` (from `frontend`) | Exit 0; 256 packages installed, 257 audited, 0 vulnerabilities. |
| `npm ls --prefix .verify-tmp\phase12e2-frontend react-router-dom react-router vitest vite @vitest/mocker tinypool --all` | Exit 0; Router 7.18.7, Vitest/mocker 5.1.2, Vite 6.4.6; Tinypool absent. |
| `npm run test --prefix .verify-tmp\phase12e2-frontend -- src/test/authentication.test.tsx src/test/componentsAndRouting.test.tsx src/test/sse.test.tsx` | Exit 0; 3 files, 10 tests passed. |
| `npm test --prefix .verify-tmp\phase12e2-frontend` | Exit 0; 5 files, 13 tests passed. |
| `npm run build --prefix .verify-tmp\phase12e2-frontend` | Exit 0; TypeScript and Vite production build succeeded. |
| `D:\orch\.venv\Scripts\python.exe -m pytest backend\tests -q --basetemp .verify-tmp\phase12e2-pytest --disable-warnings -p no:cacheprovider` | Exit 0; 143 passed, one warning. |
| `D:\orch\scripts\verify.ps1` | Exit 0; pip check clean, 143 backend tests and 13 frontend tests passed, production build succeeded. |

`npm ci` emitted existing upstream deprecation notices for `whatwg-encoding` and Recharts 2.x; these were not audit vulnerabilities and were not upgraded as unrelated work. Backend verification emitted the existing Starlette/httpx TestClient deprecation warning. `git diff --check` was also run after the changes.

## CI and remaining limitations

The existing CI workflow already runs `npm ci`, frontend tests, production build, and `npm audit`; it was not changed for this remediation. Hosted CI was not triggered from this local session, so hosted verification remains pending. This document records local results only. Future dependency updates should run clean `npm ci`, the complete tests/build, and the full audit on the repository's pinned Node.js 22.18.0 runtime before merge.
