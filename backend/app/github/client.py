"""Secure async GitHub REST API v3 client (never leaks GITHUB_TOKEN)."""

from __future__ import annotations

import re
from typing import Any

import httpx

from app.core.config import CredentialResolver
from app.github.errors import GitHubApiError, GitHubAuthError
from app.github.schemas import GitHubAuthStatus

_OWNER_REPO_RE = re.compile(r"^[A-Za-z0-9._-]+$")


class GitHubApiClient:
    """Async GitHub REST API client supporting injectable httpx transports."""

    def __init__(
        self,
        credential_resolver: CredentialResolver,
        *,
        base_url: str = "https://api.github.com",
        timeout_seconds: float = 15.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._credentials = credential_resolver
        self._base_url = base_url.rstrip("/")
        self._timeout = timeout_seconds
        self._transport = transport

    @staticmethod
    def validate_owner_repo(owner: str, repo: str) -> None:
        if (
            not _OWNER_REPO_RE.match(owner)
            or not _OWNER_REPO_RE.match(repo)
            or ".." in owner
            or ".." in repo
            or owner.startswith(".")
            or repo.startswith(".")
        ):
            raise GitHubApiError("Invalid GitHub owner or repository name")

    def _headers(self, token: str | None) -> dict[str, str]:
        headers = {
            "Accept": "application/vnd.github+json",
            "User-Agent": "Violet-Orchestrator",
            "X-GitHub-Api-Version": "2022-11-28",
        }
        if token:
            headers["Authorization"] = f"Bearer {token}"
        return headers

    def _client(self) -> httpx.AsyncClient:
        kwargs: dict[str, Any] = {
            "base_url": self._base_url,
            "timeout": self._timeout,
        }
        if self._transport is not None:
            kwargs["transport"] = self._transport
        return httpx.AsyncClient(**kwargs)

    @staticmethod
    def _sanitize(text: str, token: str | None) -> str:
        if token:
            return text.replace(token, "[REDACTED]")
        return text

    async def request_json(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
        require_auth: bool = False,
    ) -> tuple[Any, httpx.Headers]:
        token = self._credentials.get_secret("GITHUB_TOKEN")
        if require_auth and not token:
            raise GitHubAuthError("Missing credential in environment variable GITHUB_TOKEN")

        try:
            async with self._client() as client:
                response = await client.request(
                    method,
                    path,
                    headers=self._headers(token),
                    params=params,
                    json=json_body,
                )
        except httpx.RequestError as exc:
            raise GitHubApiError(
                self._sanitize(f"GitHub API request failed: {exc}", token)
            ) from exc

        if response.status_code in (401, 403):
            detail = self._sanitize(response.text[:300].strip(), token)
            raise GitHubAuthError(f"GitHub HTTP {response.status_code}: {detail}")
        if response.status_code >= 400:
            detail = self._sanitize(response.text[:300].strip(), token)
            raise GitHubApiError(f"GitHub HTTP {response.status_code}: {detail}")

        try:
            payload = response.json() if response.content else {}
        except ValueError as exc:
            raise GitHubApiError("Invalid JSON response from GitHub API") from exc
        return payload, response.headers

    async def check_auth(self, *, github_write_enabled: bool) -> GitHubAuthStatus:
        token_configured = self._credentials.has_secret("GITHUB_TOKEN")
        if not token_configured:
            return GitHubAuthStatus(
                token_configured=False,
                authenticated=False,
                github_write_enabled=github_write_enabled,
                error="GITHUB_TOKEN is not configured",
            )
        try:
            data, headers = await self.request_json("GET", "/user", require_auth=True)
            raw_scopes = headers.get("x-oauth-scopes", "")
            scopes = [s.strip() for s in raw_scopes.split(",") if s.strip()]
            return GitHubAuthStatus(
                token_configured=True,
                authenticated=True,
                username=str(data.get("login")) if isinstance(data, dict) and data.get("login") else None,
                scopes=scopes,
                github_write_enabled=github_write_enabled,
            )
        except (GitHubAuthError, GitHubApiError) as exc:
            return GitHubAuthStatus(
                token_configured=True,
                authenticated=False,
                github_write_enabled=github_write_enabled,
                error=str(exc),
            )

    async def create_repository(
        self,
        *,
        name: str,
        description: str = "",
        private: bool = False,
        auto_init: bool = False,
        org: str | None = None,
    ) -> dict[str, Any]:
        """Create a GitHub repository under the authenticated user or specified organization."""
        if not _OWNER_REPO_RE.match(name) or ".." in name:
            raise GitHubApiError(f"Invalid GitHub repository name '{name}'")
        if org is not None and (not _OWNER_REPO_RE.match(org) or ".." in org):
            raise GitHubApiError(f"Invalid GitHub organization name '{org}'")

        path = f"/orgs/{org}/repos" if org else "/user/repos"
        payload: dict[str, Any] = {
            "name": name,
            "description": description,
            "private": private,
            "auto_init": auto_init,
        }
        data, _ = await self.request_json(
            "POST",
            path,
            json_body=payload,
            require_auth=True,
        )
        if not isinstance(data, dict):
            raise GitHubApiError("Unexpected response from GitHub repository creation")
        return data
