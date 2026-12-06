"""Playwright-backed browser automation tools with URL validation."""

from __future__ import annotations

from abc import ABC, abstractmethod
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from pydantic import BaseModel, Field

from app.tools.base import BaseTool
from app.tools.errors import ToolExecutionError, ToolValidationError
from app.tools.filesystem import resolve_workspace_path
from app.tools.schemas import ToolExecutionContext

_BROWSER_AGENTS = ("qa_engineer", "frontend_engineer", "ui_ux_designer")


_BLOCKED_HOSTS = frozenset({"169.254.169.254", "metadata.google.internal"})


def validate_browser_url(url: str) -> str:
    """Allow only http:// and https:// URLs with a non-empty host, blocking metadata endpoints."""
    cleaned = url.strip()
    parsed = urlparse(cleaned)
    if parsed.scheme.lower() not in {"http", "https"}:
        raise ToolValidationError(
            f"Unsupported URL scheme '{parsed.scheme}'; only http and https are allowed"
        )
    if not parsed.netloc:
        raise ToolValidationError("URL must include a hostname")
    hostname = (parsed.hostname or "").lower()
    if hostname in _BLOCKED_HOSTS:
        raise ToolValidationError(f"Access to metadata host '{hostname}' is forbidden")
    return cleaned


class BrowserBackend(ABC):
    """Abstraction over headless browser automation (Playwright in production, mock in tests)."""

    @abstractmethod
    async def navigate(self, url: str, timeout_ms: int) -> dict[str, Any]:
        """Navigate to URL and return title, final URL, and HTTP status."""

    @abstractmethod
    async def extract_text(self, url: str, selector: str | None, timeout_ms: int) -> dict[str, Any]:
        """Navigate to URL and extract text from selector or document body."""

    @abstractmethod
    async def click(self, url: str, selector: str, timeout_ms: int) -> dict[str, Any]:
        """Navigate to URL and click the matching selector."""

    @abstractmethod
    async def screenshot(self, url: str, output_path: Path, full_page: bool, timeout_ms: int) -> dict[str, Any]:
        """Navigate to URL and save a PNG screenshot to output_path."""


class PlaywrightBrowserBackend(BrowserBackend):
    """Real Playwright Chromium backend loaded lazily when browser tools execute."""

    async def _run_with_page(self, fn: Any) -> Any:
        try:
            from playwright.async_api import async_playwright
        except ImportError as exc:
            raise ToolExecutionError(
                "Playwright is not installed in the backend environment. "
                "Install 'playwright' and Chromium browsers to run live browser automation."
            ) from exc

        async with async_playwright() as pw:
            browser = await pw.chromium.launch(headless=True)
            try:
                page = await browser.new_page()
                return await fn(page)
            finally:
                await browser.close()

    async def navigate(self, url: str, timeout_ms: int) -> dict[str, Any]:
        async def _op(page: Any) -> dict[str, Any]:
            response = await page.goto(url, timeout=timeout_ms, wait_until="domcontentloaded")
            return {
                "url": page.url,
                "title": await page.title(),
                "status_code": response.status if response is not None else None,
            }

        return await self._run_with_page(_op)

    async def extract_text(self, url: str, selector: str | None, timeout_ms: int) -> dict[str, Any]:
        async def _op(page: Any) -> dict[str, Any]:
            await page.goto(url, timeout=timeout_ms, wait_until="domcontentloaded")
            target_sel = selector or "body"
            text = await page.inner_text(target_sel, timeout=timeout_ms)
            return {
                "url": page.url,
                "selector": target_sel,
                "text": text[:8000],
            }

        return await self._run_with_page(_op)

    async def click(self, url: str, selector: str, timeout_ms: int) -> dict[str, Any]:
        async def _op(page: Any) -> dict[str, Any]:
            await page.goto(url, timeout=timeout_ms, wait_until="domcontentloaded")
            await page.click(selector, timeout=timeout_ms)
            return {
                "url": page.url,
                "selector": selector,
                "clicked": True,
                "title": await page.title(),
            }

        return await self._run_with_page(_op)

    async def screenshot(
        self, url: str, output_path: Path, full_page: bool, timeout_ms: int
    ) -> dict[str, Any]:
        async def _op(page: Any) -> dict[str, Any]:
            await page.goto(url, timeout=timeout_ms, wait_until="domcontentloaded")
            output_path.parent.mkdir(parents=True, exist_ok=True)
            await page.screenshot(path=str(output_path), full_page=full_page, timeout=timeout_ms)
            return {
                "url": page.url,
                "saved_path": str(output_path),
                "bytes": output_path.stat().st_size if output_path.exists() else 0,
            }

        return await self._run_with_page(_op)


class BrowserNavigateInput(BaseModel):
    url: str = Field(min_length=1)
    timeout_seconds: float = Field(default=20.0, gt=0.5, le=120.0)


class BrowserNavigateOutput(BaseModel):
    url: str
    title: str
    status_code: int | None = None


class BrowserNavigateTool(BaseTool):
    id = "browser.navigate"
    name = "Browser Navigate (Playwright)"
    category = "browser"
    description = "Open an HTTP/HTTPS URL using Playwright and return title and status."
    input_model = BrowserNavigateInput
    output_model = BrowserNavigateOutput
    required_permissions = ("repo:read",)
    allowed_agent_ids = _BROWSER_AGENTS
    default_timeout_seconds = 30.0

    def __init__(self, backend: BrowserBackend) -> None:
        self._backend = backend

    async def run(
        self, validated_input: BaseModel, context: ToolExecutionContext
    ) -> BrowserNavigateOutput:
        assert isinstance(validated_input, BrowserNavigateInput)
        safe_url = validate_browser_url(validated_input.url)
        data = await self._backend.navigate(safe_url, int(validated_input.timeout_seconds * 1000))
        return BrowserNavigateOutput.model_validate(data)


class BrowserExtractTextInput(BaseModel):
    url: str = Field(min_length=1)
    selector: str | None = None
    timeout_seconds: float = Field(default=20.0, gt=0.5, le=120.0)


class BrowserExtractTextOutput(BaseModel):
    url: str
    selector: str
    text: str


class BrowserExtractTextTool(BaseTool):
    id = "browser.extract_text"
    name = "Browser Extract Text (Playwright)"
    category = "browser"
    description = "Navigate to an HTTP/HTTPS page and extract visible text from a selector."
    input_model = BrowserExtractTextInput
    output_model = BrowserExtractTextOutput
    required_permissions = ("repo:read",)
    allowed_agent_ids = _BROWSER_AGENTS
    default_timeout_seconds = 30.0

    def __init__(self, backend: BrowserBackend) -> None:
        self._backend = backend

    async def run(
        self, validated_input: BaseModel, context: ToolExecutionContext
    ) -> BrowserExtractTextOutput:
        assert isinstance(validated_input, BrowserExtractTextInput)
        safe_url = validate_browser_url(validated_input.url)
        data = await self._backend.extract_text(
            safe_url, validated_input.selector, int(validated_input.timeout_seconds * 1000)
        )
        return BrowserExtractTextOutput.model_validate(data)


class BrowserClickInput(BaseModel):
    url: str = Field(min_length=1)
    selector: str = Field(min_length=1)
    timeout_seconds: float = Field(default=20.0, gt=0.5, le=120.0)


class BrowserClickOutput(BaseModel):
    url: str
    selector: str
    clicked: bool
    title: str


class BrowserClickTool(BaseTool):
    id = "browser.click"
    name = "Browser Click Element (Playwright)"
    category = "browser"
    description = "Navigate to an HTTP/HTTPS page and click a UI element via CSS selector."
    input_model = BrowserClickInput
    output_model = BrowserClickOutput
    required_permissions = ("repo:read",)
    allowed_agent_ids = _BROWSER_AGENTS
    default_timeout_seconds = 30.0

    def __init__(self, backend: BrowserBackend) -> None:
        self._backend = backend

    async def run(
        self, validated_input: BaseModel, context: ToolExecutionContext
    ) -> BrowserClickOutput:
        assert isinstance(validated_input, BrowserClickInput)
        safe_url = validate_browser_url(validated_input.url)
        data = await self._backend.click(
            safe_url, validated_input.selector, int(validated_input.timeout_seconds * 1000)
        )
        return BrowserClickOutput.model_validate(data)


class BrowserScreenshotInput(BaseModel):
    url: str = Field(min_length=1)
    output_path: str = Field(default="artifacts/screenshot.png", min_length=1)
    full_page: bool = False
    timeout_seconds: float = Field(default=20.0, gt=0.5, le=120.0)


class BrowserScreenshotOutput(BaseModel):
    url: str
    saved_path: str
    bytes: int


class BrowserScreenshotTool(BaseTool):
    id = "browser.screenshot"
    name = "Browser Screenshot (Playwright)"
    category = "browser"
    description = "Capture a PNG screenshot of an HTTP/HTTPS URL inside the workspace."
    input_model = BrowserScreenshotInput
    output_model = BrowserScreenshotOutput
    required_permissions = ("repo:read",)
    allowed_agent_ids = _BROWSER_AGENTS
    default_timeout_seconds = 30.0

    def __init__(self, backend: BrowserBackend) -> None:
        self._backend = backend

    async def run(
        self, validated_input: BaseModel, context: ToolExecutionContext
    ) -> BrowserScreenshotOutput:
        assert isinstance(validated_input, BrowserScreenshotInput)
        safe_url = validate_browser_url(validated_input.url)
        target, rel = resolve_workspace_path(
            Path(context.workspace_root), validated_input.output_path
        )
        data = await self._backend.screenshot(
            safe_url,
            target,
            validated_input.full_page,
            int(validated_input.timeout_seconds * 1000),
        )
        return BrowserScreenshotOutput(
            url=str(data["url"]),
            saved_path=rel,
            bytes=int(data.get("bytes", 0)),
        )
