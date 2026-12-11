# Changelog

Release notes for user-facing milestones. Historical implementation details remain in the phase documents under `docs/`.

## 0.7.0 — Release review (recommended, not yet tagged)

This release candidate collects the Phase 12 production-readiness milestones. No official release has been published.

- Added persistent task messaging, bounded reliability and recovery behavior, evidence-based code review, and SQLite/SSE performance improvements.
- Added secure dashboard authentication with bearer and browser-session flows, CSRF and Origin validation, and SSE session revocation.
- Hardened HTTP MCP networking with public-address validation, DNS-pinned connections, redirect/proxy protections, and bounded responses.
- Added cross-platform workspace path protections, dependency remediation, isolated test runtime paths, and regression coverage.
- Added reproducible CI, dependency and secret audits, hardened Docker images, Compose deployment configuration, and synthetic container/backup/restore smoke checks.
- Documented production configuration, backup and restoration procedures, operating limitations, and remaining risks.

### Verification

Hosted VIO CI run [48848135386](https://github.com/Avenash005/vio/actions/runs/48848135386) completed successfully on 2026-12-11 for commit `3e6259f73e94a1094dab68ee900140646aaf4a41`, with six successful jobs: Ubuntu and Windows backend regressions, frontend tests/build, dependency audit, secret scan, and container deployment smoke. See [Phase 12G release readiness](docs/engineering/PHASE12G_RELEASE_READINESS.md) for the local verification evidence and limitations.

## 0.6.0 and earlier

Earlier milestones established the platform foundation, model/provider infrastructure, multi-agent execution, permission-checked tools and MCP, GitHub engineering workflows, and React dashboard. Their phase-specific documentation is retained under `docs/`.
