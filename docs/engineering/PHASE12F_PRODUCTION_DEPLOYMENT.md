# Phase 12F — Production Deployment Infrastructure

## Deployment shape

VIO is packaged as a single-process FastAPI backend and a static frontend served by Nginx. Compose places both services on a private bridge network; only the frontend publishes a host port, bound to loopback by default. An operator-managed TLS reverse proxy terminates HTTPS on the public interface and forwards the same origin to the loopback port. The backend is not published on the host. Nginx forwards `/api/*` and `/health`, disables response buffering for SSE, and serves the compiled SPA with history fallback.

The backend runs one Uvicorn worker because the SQLite store and authentication sessions are process-local. Its image installs only the hash-locked backend requirements and copies the app plus YAML configuration; the frontend image uses `npm ci` and contains only the compiled static assets and Nginx. Both containers run as non-root, drop Linux capabilities, disallow privilege escalation, and use read-only root filesystems. Persistent SQLite state, workspace content, and application logs share the named `vio-data` volume mounted at `/violet`.

## Files

- `Dockerfile`: Python 3.12.10 backend image; hash-locked install followed by removal of test-only packages from the shared development lock; non-root runtime; one Uvicorn process.
- `frontend/Dockerfile`: Node 22.18.0 build stage and non-root Nginx runtime.
- `frontend/deploy/nginx.conf`: same-origin proxy, SSE buffering disabled, static route fallback, and health forwarding.
- `compose.yaml`: private service network, backend health dependency, persistent data, loopback-only frontend publish, restart/shutdown/resource settings, and mandatory production environment values.
- `.dockerignore` and `frontend/.dockerignore`: exclude credentials, runtime state, tests, caches, Git metadata, and development dependencies from the relevant build contexts.
- `deploy/production.env.example`: placeholder-only environment template.

## Prerequisites and configuration

Use Docker Engine with Compose v2.39 or newer, since this deployment uses modern Compose health dependency and tmpfs options. Provide a trusted TLS terminator (for example, an operator-managed host proxy) that serves the configured HTTPS origin and forwards requests to `127.0.0.1:8080`. The TLS proxy must not expose the backend container or another untrusted route to its network.

Create the real environment file from the template and replace the token placeholder with a securely generated random value. Never commit the real file or include credentials in an image, build argument, browser asset, URL, or log.

```powershell
Copy-Item deploy\production.env.example deploy\.env.production
D:\orch\.venv\Scripts\python.exe -c "import secrets; print(secrets.token_urlsafe(48))"
# Edit deploy\.env.production locally; set VIOLET_API_TOKEN and the exact HTTPS VIOLET_PUBLIC_ORIGIN.
docker compose --env-file deploy\.env.production config --quiet
docker compose --env-file deploy\.env.production up -d --build
docker compose --env-file deploy\.env.production ps
```

The sample is intentionally not a valid operator configuration until its token and origin placeholders are replaced. Compose requires both `VIOLET_API_TOKEN` and `VIOLET_PUBLIC_ORIGIN`; backend startup independently validates that production has a non-empty token and a valid HTTPS origin without path, query, fragment, or embedded credentials. `VIOLET_ENV=production` also enables the existing authentication requirement and secure session cookies. Do not set `VIOLET_HOST` to a public host; Compose fixes it to `0.0.0.0` inside the un-published backend container.

Optional provider credentials in the template are blank by default. Set only the providers in use: `OPENAI_API_KEY`, `ANTHROPIC_API_KEY`, `GEMINI_API_KEY`, `OPENROUTER_API_KEY`, and `GITHUB_TOKEN`. Local Ollama can be selected with `VIOLET_OLLAMA_BASE_URL`; the default loopback address inside a container refers to that container, so a host Ollama endpoint requires an explicitly configured reachable address and operator-reviewed network policy. MCP configuration remains in `config/mcp.yaml`; Phase 12B HTTP MCP destination protections are unchanged. Local MCP stdio behavior remains the backend's existing behavior.

For local development, continue using the documented virtual environment and Vite proxy. Do not use this production Compose configuration as a development shortcut; development intentionally has different auth and origin defaults.

### Repository-backed agent projects

The image intentionally excludes `.git` metadata. A task using a new project ID can use the existing isolated-directory fallback, but it cannot create a Git worktree from `/app` because the packaged application tree is not a Git repository. For Git history/worktree workflows, make the repository available under the persistent workspace volume and create the VIO project with its repository path pointing to that in-container path. Do not mount the host Docker socket or the VIO application source tree into the backend. Repository population and access tokens remain operator-controlled.

## Security boundaries and operational behavior

- **Ingress:** only Nginx publishes a port, and that binding is `127.0.0.1` by default. Public TLS is delegated to a trusted operator-managed terminator. Set `VIOLET_PUBLIC_ORIGIN` to the exact public HTTPS origin; browser login, CSRF, CORS, cookies, REST, and SSE remain same-origin.
- **Backend access:** backend port 8000 is Compose-internal and has no `ports` mapping. Do not add a direct host/public mapping. Backend ignores forwarded headers because Uvicorn proxy-header trust is not enabled; do not rely on forwarded client address or scheme for security decisions.
- **Authentication:** the existing single-operator token, HttpOnly/Secure/SameSite session cookie, CSRF checks, rate limiting, expiry and SSE revocation remain application-managed. Sessions are process-local and are invalidated on restart. One backend process is required; do not increase worker count or scale replicas.
- **Filesystem:** `/app` (application and bundled config) is image-owned. `/violet/data`, `/violet/workspace`, and `/violet/logs` are writable persistent volume paths. The container's image root is read-only; only required temporary directories are tmpfs.
- **Secrets:** environment variables are injected at runtime from an operator-owned file. The environment file is not copied into either build context. Docker administrators and host root remain trusted with access to container configuration and environment.
- **Network egress:** Compose's bridge network is private to the deployment but allows the backend normal outbound connectivity for configured providers. It is not configured as an `internal: true` network, which would break the supported provider integrations. Restrict outbound destinations at the host/firewall layer where required.
- **MCP:** no MCP transport policy is relaxed. Review public HTTP MCP destinations under the existing Phase 12B policy; local integrations should continue using supported stdio/in-process transports.

## Health, startup, and shutdown

The backend health check calls unauthenticated `/health` over container loopback. The frontend health check asks Nginx to proxy `/health` to the backend. Frontend startup waits for backend health. Compose uses `restart: unless-stopped`; backend gets 45 seconds and frontend 20 seconds to stop. Uvicorn receives SIGTERM, and FastAPI lifespan stops provider health monitoring and the scheduler, closes the provider manager and SQLite worker. The container init process reaps children. Review health status and logs with:

```powershell
docker compose --env-file deploy\.env.production ps
docker compose --env-file deploy\.env.production logs --tail 200 backend frontend
```

Logs go to container stdout/stderr for collection by the host's configured Docker logging driver. The application also writes its redacted log file under the persistent volume. Configure host log rotation/retention; do not store unlimited container or file logs.

## Deployment CI

The existing GitHub Actions workflow retains its Windows and Ubuntu backend regressions, frontend tests/build, dependency audits, and secret scan. A least-privilege container smoke job validates Compose, builds both images, and starts uniquely named disposable deployment and restore projects using a runtime-generated synthetic credential. A loopback-only test TLS proxy uses an ephemeral test certificate. The smoke checks health, SPA/API routing, authentication and cookie flags, CSRF, REST, SSE, logout revocation, restart session invalidation, graceful shutdown, SQLite online backup, and restore integrity in a separate named volume. It inspects container restrictions and removes only the two run-scoped projects and volumes. The workflow does not publish images or deploy publicly. A local workflow syntax check is not evidence of hosted CI execution; see the [consolidated verification report](PHASE12F_VERIFICATION.md) for status.

## Data backup, restore, upgrades, and rollback

Back up the SQLite database through SQLite's online backup API, not by copying a live database file. This creates a consistent snapshot even when WAL mode is in use:

```powershell
docker compose --env-file deploy\.env.production exec -T backend python -c "import sqlite3; src=sqlite3.connect('/violet/data/violet_orchestrator.db'); dst=sqlite3.connect('/tmp/vio-backup.db'); src.backup(dst); dst.close(); src.close()"
docker compose --env-file deploy\.env.production cp backend:/tmp/vio-backup.db .\vio-backup.db
```

The commands above produce a consistent SQLite snapshot. For verification, copy the backup to a disposable location and run SQLite integrity and record-count checks there; never restore over the active volume for a test. A restore into the actual deployment is an outage procedure: stop the stack, preserve a copy of the current database, place the verified backup at `/violet/data/violet_orchestrator.db`, then start the stack and confirm health and expected records before reopening ingress. Keep database and application versions compatible; migrations can make rollback to an older binary unsafe.

SQLite backup does not include `/violet/workspace`. Back up workspace repositories and files separately with a volume-aware archive or storage snapshot that preserves permissions and symlinks. Restore the workspace into the corresponding path in a separate disposable volume and verify expected synthetic files before using it. Configure and periodically test an off-host backup schedule for both the database and workspace. Protect backups as sensitive application data.

For an upgrade, preserve the current image reference and take a verified backup first. Build and start the new images with `docker compose ... up -d --build`; check service health and application behavior before removing older image layers. Rollback uses the previously retained image/version with the same persistent volume. If a release changes the SQLite schema, verify migration compatibility and restore from backup before rollback when the old binary cannot read the migrated schema. Do not remove the named volume during upgrades or rollback. `docker compose down` preserves it; `down -v` is destructive and is not part of the operational procedure.

Sessions are intentionally ephemeral: restart or replacement revokes every browser session, requiring operator login again. SQLite, workspace and logs survive container restart because they are volume-backed.

## Verification evidence and limitations

The detailed Phase 12F verification outcome, including the current local rerun status, container evidence, regression commands, audits, and runtime-data integrity checks, is maintained in [PHASE12F_VERIFICATION.md](PHASE12F_VERIFICATION.md). Historical 12F.3 container results are retained there as prior evidence and are distinguished from checks repeated for the final 12F run.

The Compose deployment intentionally delegates public TLS to a trusted, operator-managed TLS terminator. Compose's frontend listener is loopback-only HTTP; it does not configure certificates or publish an HTTPS listener. Never interpret a successful loopback health check as proof of public TLS configuration.

Known constraints: TLS termination is delegated to an operator-managed trusted proxy; Compose itself does not configure certificates or serve public HTTPS. Process-local auth sessions require a single backend instance. Container bridge networking does not replace host firewall egress policy. The Python and Node image tags are version-pinned, but are not pinned by digest; the Debian `git` OS package is installed from the current Bookworm package repository and is not snapshot-pinned. The backend uses the default SQLite journal configuration and must remain on a single host/local volume with appropriate backup procedures; shared network filesystems are not certified.

The [Phase 12F verification report](PHASE12F_VERIFICATION.md) contains historical phase evidence and a Phase 12G addendum recording the completed hosted run. Current local release-review results are in [PHASE12G_RELEASE_READINESS.md](PHASE12G_RELEASE_READINESS.md).

The shared backend lock includes pytest and its test-only dependencies. The production backend image installs that hash-verified lock and then removes `pytest`, `pytest-asyncio`, `colorama`, `iniconfig`, `packaging`, `pluggy`, and `pygments`; `pip check` passed in the resulting image. The frontend runtime contains only Nginx and compiled assets, without Node.js or npm.

The Dockerfiles use version tags rather than digest-pinned `FROM` references. This run recorded the resolved base digests, but later builds can resolve different base layers under the same tags. The Debian Git package is also not pinned to a snapshot. Pinning all base and OS package digests remains a reproducibility improvement for a later approved deployment-hardening change.
