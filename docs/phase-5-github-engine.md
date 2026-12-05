# Phase 5 — GitHub Engineering Engine

## Overview

Phase 5 implements the GitHub Engineering Engine (`backend/app/github/`), providing authenticated GitHub discovery and repository analysis, isolated worktree Git operations, Conventional Commit generation, pull request and issue management, and strict approval/protected-branch controls.

## Security & Approval Controls

- **Default Read-Only Remote Policy:** `security.github_write_enabled` remains `false` by default in `config/settings.yaml`. Remote pushes, PR creation, PR reviews, PR merges, and issue creation raise `GitHubWriteDisabledError` (`403 Forbidden`) when disabled.
- **Protected Branch Guard:** Pushing directly to `main` or `master`, creating a branch named `main`/`master`, or opening a PR from `main`/`master` is unconditionally blocked (`ProtectedBranchError`).
- **Explicit Approval Gates:** Local commits (`git_commit`), pushes (`github_push`), PR creation (`github_create_pr`), reviews, merges, and issue writes require explicit `approved=True` and `approved_by`.
- **Credential Safety & Auditing:** `GITHUB_TOKEN` is read solely via `CredentialResolver` for `Authorization: Bearer` headers and redacted from errors and `ToolAuditLogStore` entries.
