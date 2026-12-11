# Phase 12C — Secure Authentication Integration

## Architecture and trust boundary

VIO remains a single-operator service. `VIOLET_API_TOKEN` is the operator's master credential. Authorized programmatic clients continue to send it as `Authorization: Bearer <token>` (the legacy `X-Violet-Token` header remains compatible). The browser does not receive the configured token from the server, compile-time settings, or a built asset.

The browser authenticates by POSTing the operator credential to `/api/v1/auth/login` over the configured API origin. On success the service returns a cryptographically random opaque session identifier in an `HttpOnly`, `SameSite=Strict` cookie. The server indexes sessions by SHA-256 of the opaque identifier and stores session state only in process memory. The operator credential is checked with constant-time comparison and is not logged or retained by the frontend after the login attempt. The session's CSRF value is held in process memory by the page and is not written to local or session storage.

The trust boundary is the operator-controlled browser and local backend. This is not multi-user authentication or RBAC: every authenticated session has the same operator authority. A browser session lasts eight hours (absolute expiry); logout revokes it immediately. Process restart revokes all sessions. The in-memory session store and per-process login limiter require a single backend process. Multi-worker deployments need a shared, atomic session store and coordinated rate limiting before they can provide consistent revocation.

## REST and CSRF

When API authentication is required, protected `/api/v1/*` routes accept a valid bearer token or a live browser session. Public authentication bootstrap routes are `/api/v1/auth/status`, `/api/v1/auth/login`, `/api/v1/auth/logout`, and the existing health routes. Login/logout require an exact allowed `Origin`. Mutating requests authenticated by a cookie require both an exact allowed `Origin` and matching `X-Violet-CSRF`; bearer requests retain their existing non-cookie client behavior. Read-only requests use the `SameSite=Strict` cookie. CORS permits credentials only for explicit local development origins or the configured production origin.

Login failures return generic messages. Login attempts are bounded to ten per client address per fifteen-minute window, with a cap on tracked client buckets. The address is taken from the direct ASGI peer; forwarded headers are not trusted for rate accounting.

## SSE

`/api/v1/orchestrator/stream` is protected by the same authentication middleware before response streaming begins. Native EventSource sends the same-origin session cookie, and no credential appears in the URL. A browser-session stream rechecks its session at one-second intervals (including event wait time) and closes after expiry or revocation. Logout also causes the frontend to unmount/close the stream. The frontend checks authentication status after stream errors and stops retrying when the session is no longer valid; transient network failures retain bounded-backoff reconnection.

## Configuration and deployment

### Local development

Loopback development may omit `VIOLET_API_TOKEN`, preserving the existing tokenless local development workflow. If a token is configured or `require_api_auth` is enabled, the dashboard prompts for it and uses a cookie session. Vite proxies `/api` and `/health` to the backend; leave the dashboard API base URL empty for this same-origin browser flow. Development cookies omit `Secure` only for local HTTP operation. Explicit Vite origins on ports 5173 and 4173 are allowed.

### Production and non-loopback deployments

Set a non-empty `VIOLET_API_TOKEN`, run behind HTTPS, and set `VIOLET_PUBLIC_ORIGIN` to the exact public `https://` origin serving the dashboard and API. `build_app_settings` rejects production/non-loopback configuration without these requirements. Serve the frontend and API through one same-origin reverse proxy; do not expose the backend directly over plaintext HTTP. Production cookies set `Secure`, `HttpOnly`, and `SameSite=Strict`. The proxy must preserve browser `Origin`; VIO does not trust forwarded host/protocol headers as authentication evidence.

Do not put the master token in `VITE_*` variables, source files, URLs, browser storage, or logs. The login form sends it only in a same-origin HTTPS request in production. The UI clears the input after submission.

## Actual controls and limitations

- Random session and CSRF values use Python's `secrets` module. The session identifier is not stored in plaintext server-side.
- Sessions are process-local, expire absolutely after eight hours, and are revoked at logout or process restart.
- Cookie-authenticated mutations require same-origin CSRF validation; bearer clients remain supported.
- CORS is an origin browser policy, not an API authentication mechanism. Exact Origin checks protect login/logout and cookie-authenticated writes.
- FastAPI API documentation endpoints remain available in local development and are disabled in production.
- The login limiter is process-local and IP-based; it is not a substitute for deployment-level network rate limiting.
- Session revocation checks on active SSE streams have up to approximately one second of detection delay. Bytes already delivered cannot be recalled.
- A reverse proxy and browser must use the configured public origin. Cross-origin dashboard-to-API cookie sessions are intentionally unsupported; use the same-origin proxy or bearer authentication for programmatic clients.
- The same operator token gives full operator authority; no per-user identity or authorization scopes are introduced.

## Regression evidence

Deterministic synthetic-credential tests are in `backend/tests/test_authentication.py`. They cover protected REST/SSE, bearer compatibility, login/logout, cookie flags, CSRF and origin rejection, bounded login attempts, secure production cookies, session expiry/revocation, and active stream closure. Frontend tests cover the login gate and SSE auth-loss handling. No live provider or external service is used by these tests.
