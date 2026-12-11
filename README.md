# Violet Orchestrator (VIO)

Violet Orchestrator is a single-operator AI engineering platform that coordinates configured local and cloud language models with specialized agents. It supports planning and execution of engineering tasks, controlled tool use, QA and code review, isolated repository worktrees, and approval-gated GitHub operations.

**Organization:** Violet Star  
**Release line:** `0.7.0` (recommended; pre-1.0)
**Project milestone:** Phase 12 production-readiness review

## Architecture

The application has two parts:

- **Backend:** Python 3.12.10 and FastAPI. YAML configuration defines agents, providers, and policy. The model gateway and router connect providers; the orchestrator runs a bounded five-slot scheduler; tools are registered and permission checked; SQLite stores projects, conversations, tasks, approvals, and execution records. Git worktrees isolate repository tasks.
- **Dashboard:** React, TypeScript, and Vite assets served by Nginx in the production container. REST and server-sent events use the same origin through Nginx.
- **Persistence:** SQLite database, workspace files/repositories, and application log files live in separate directories. The Compose deployment stores all three in a named data volume.

## Capabilities

- Configure multiple local and hosted model providers, discover available models, route inference by capability and resource constraints, stream results, and track in-memory usage.
- Coordinate the registered specialized agents through tasks, shared context, messaging, pause/resume/cancel, approvals, QA remediation, and evidence-backed code review.
- Use policy-checked filesystem, terminal, browser, Git, and MCP tools with audit logging and approval gates for sensitive operations.
- Inspect and manage GitHub repositories, branches, pull requests, issues, reviews, and publication workflows. GitHub writes are disabled by default and require explicit policy and approval.
- Use the dashboard for system status, agents, models, tasks, Command Space, tools, GitHub workflows, and live execution events.

Provider credentials and GitHub access are optional. External provider calls, GitHub changes, and local model availability depend on operator configuration. The project does not include a hosted multi-user service, per-user RBAC, or managed public deployment.

## Local installation

Requirements: Python 3.12.10 and Node.js 22.18.0. In PowerShell from the repository root:

```powershell
uv venv .venv --python 3.12.10
uv pip install --python .\.venv\Scripts\python.exe --require-hashes -r backend\requirements.lock.txt
Copy-Item .env.example .env
```

Keep `.env` private. Add only credentials for providers you intend to use. For local loopback development, start the backend and dashboard in separate terminals:

```powershell
.\.venv\Scripts\python.exe -m uvicorn app.main:app --app-dir backend --host 127.0.0.1 --port 8000
```

```powershell
cd frontend
npm ci
npm run dev
```

Open the Vite URL printed in the frontend terminal. Its development proxy forwards `/api` and `/health` to the backend. Local loopback development may run without an API token; this mode is for a trusted single-user machine only. Use `D:\orch\.venv\Scripts\python.exe -m pytest backend\tests -c backend\pytest.ini -q` and, from `frontend\`, `npm test` and `npm run build` to run checks.

## Authentication and network security

Loopback development can omit `VIOLET_API_TOKEN`. VIO requires a non-empty token and HTTPS `VIOLET_PUBLIC_ORIGIN` when running in production, binding beyond loopback, or enabling required authentication. The browser login exchanges the operator token for an HttpOnly, Secure production cookie; cookie-authenticated writes enforce Origin and CSRF checks. API clients can use the bearer token. Production sessions are process-local and are revoked when the backend restarts. VIO supports one backend process; do not scale workers or replicas.

Never expose the backend port directly. Production Compose publishes the frontend on loopback only; place a trusted TLS reverse proxy in front of it. Restrict outbound traffic at the host/firewall when needed. HTTP MCP destinations are subject to public-address validation and DNS pinning; configure MCP servers only in operator-controlled `config/mcp.yaml`. See [the threat model](docs/security/THREAT_MODEL.md), [authentication controls](docs/security/PHASE12C_AUTHENTICATION.md), and [MCP network policy](docs/security/PHASE12B_MCP_NETWORK_SECURITY.md).

## Docker deployment

Use Docker Engine and Compose v2.39 or newer. Follow the full [production deployment guide](docs/engineering/PHASE12F_PRODUCTION_DEPLOYMENT.md). The short setup is:

```powershell
Copy-Item deploy\production.env.example deploy\.env.production
D:\orch\.venv\Scripts\python.exe -c "import secrets; print(secrets.token_urlsafe(48))"
# Set VIOLET_API_TOKEN and the exact public HTTPS VIOLET_PUBLIC_ORIGIN in deploy\.env.production.
docker compose --env-file deploy\.env.production config --quiet
docker compose --env-file deploy\.env.production up -d --build
docker compose --env-file deploy\.env.production ps
```

The environment file must remain private and outside the image. Compose keeps the backend on its private network without a host port, binds the frontend to `127.0.0.1`, and uses non-root containers with read-only roots, dropped capabilities, and `no-new-privileges`. The operator-managed reverse proxy supplies public TLS. The deployment has no automatic image publishing or public deployment workflow. Production deployment to a public environment has not been verified.

## Backup and restoration

Back up the live SQLite database with SQLite's online backup API; copying the active database file can omit WAL state. For example:

```powershell
docker compose --env-file deploy\.env.production exec -T backend python -c "import sqlite3; src=sqlite3.connect('/violet/data/violet_orchestrator.db'); dst=sqlite3.connect('/tmp/vio-backup.db'); src.backup(dst); dst.close(); src.close()"
docker compose --env-file deploy\.env.production cp backend:/tmp/vio-backup.db .\vio-backup.db
```

Verify a copy of the backup in a disposable location with `PRAGMA integrity_check` before relying on it. Back up `/violet/workspace` separately with a volume-aware snapshot/archive that preserves permissions and symlinks. Store protected off-host copies and periodically test restoring both database and workspace into separate volumes. A real restore is an outage procedure: stop services, preserve the current data, restore the verified backup, start the stack, and verify health and expected records before reopening ingress. Do not use `docker compose down -v` during routine operations. See the deployment guide for detailed commands and rollback considerations.

Historical integrity of the checkout's runtime database and log data is **UNKNOWN** because there was no pre-incident baseline. No conclusion about that historical state is implied by current test isolation results.

## Operational limitations and responsibilities

- VIO is a single-operator application using a shared operator token, not per-user role-based access control. Protect the host, token, provider credentials, GitHub token, and backups.
- Browser sessions are in-memory and expire on process restart. SQLite and workspace state persist on the volume; one backend process is required.
- The operator manages TLS termination, firewall and egress policy, provider credentials, log rotation/retention, off-host backups, restore drills, and release/rollback decisions.
- Container base images use version tags, not immutable digests; the OS Git package is not snapshot-pinned. Reproducible image inputs can change over time.
- SQLite on shared network filesystems and multi-host deployments are not certified. Repository Git worktrees require the repository to be available inside the persistent workspace; the application image itself is not a Git checkout.
- Local production readiness and synthetic CI deployment checks do not establish availability, scaling, disaster recovery, or security of any public deployment.

## Release verification

The Phase 12F hosted workflow passed all six jobs on commit `3e6259f73e94a1094dab68ee900140646aaf4a41` (run [48848135386](https://github.com/Avenash005/vio/actions/runs/48848135386)). Phase 12G local verification and the release recommendation are recorded in [the release-readiness report](docs/engineering/PHASE12G_RELEASE_READINESS.md). No tag or GitHub release has been created.
