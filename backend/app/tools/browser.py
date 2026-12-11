"""Playwright-backed browser automation tools with URL validation."""

from __future__ import annotations

from abc import ABC, abstractmethod
import ipaddress
import socket
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from pydantic import BaseModel, Field

from app.tools.base import BaseTool
from app.tools.errors import ToolExecutionError, ToolPermissionDeniedError, ToolValidationError
from app.tools.filesystem import enforce_agent_write_scope, resolve_workspace_path
from app.tools.schemas import ToolExecutionContext

_BROWSER_AGENTS = ("qa_engineer", "frontend_engineer", "ui_ux_designer")
_ALLOWED_SCREENSHOT_SUFFIXES = (".png", ".jpg", ".jpeg", ".webp")
_ALLOWED_LOCAL_DEV_PORTS = frozenset({4173, 5173})

_BLOCKED_HOSTS = frozenset(
    {
        "169.254.169.254",
        "169.254.170.2",
        "metadata.google.internal",
        "metadata.goog",
        "fd00:ec2::254",
    }
)


def _is_blocked_ip(
    ip_obj: ipaddress.IPv4Address | ipaddress.IPv6Address,
    *,
    scheme: str,
    port: int | None,
) -> bool:
    if isinstance(ip_obj, ipaddress.IPv6Address) and ip_obj.ipv4_mapped is not None:
        return _is_blocked_ip(ip_obj.ipv4_mapped, scheme=scheme, port=port)
    if ip_obj.is_loopback:
        return not (scheme == "http" and port in _ALLOWED_LOCAL_DEV_PORTS)
    # RFC 6598 CGNAT (100.64.0.0/10) + private/link-local/multicast/reserved/unspecified
    if isinstance(ip_obj, ipaddress.IPv4Address) and ip_obj in ipaddress.ip_network("100.64.0.0/10"):
        return True
    return (
        ip_obj.is_private
        or ip_obj.is_link_local
        or ip_obj.is_multicast
        or ip_obj.is_reserved
        or ip_obj.is_unspecified
    )


def _is_noncanonical_ip_host(hostname: str) -> bool:
    """Reject decimal, octal, or hex IPv4 aliases like 2130706433, 0x7f000001, or 0177.0.0.1."""
    clean = hostname.strip("[]")
    try:
        ipaddress.ip_address(clean)
        return False  # canonical IP literal is checked directly by ipaddress
    except ValueError:
        pass
    try:
        socket.inet_aton(clean)
        return True  # non-canonical numeric/octal/hex IPv4 accepted by inet_aton!
    except OSError:
        return False


def validate_browser_url(url: str) -> str:
    """Allow safe http/https URLs while blocking SSRF, metadata, private/link-local, and non-dev loopback targets."""
    cleaned = url.strip()
    parsed = urlparse(cleaned)
    scheme = parsed.scheme.lower()
    if scheme not in {"http", "https"}:
        raise ToolValidationError(
            f"Unsupported URL scheme '{parsed.scheme}'; only http and https are allowed"
        )
    if parsed.username is not None or parsed.password is not None:
        raise ToolValidationError("Embedded credentials in URLs are forbidden")
    if not parsed.netloc:
        raise ToolValidationError("URL must include a hostname")
    hostname = (parsed.hostname or "").strip().rstrip(".").lower()
    if not hostname:
        raise ToolValidationError("URL must include a valid hostname")
    if hostname in _BLOCKED_HOSTS:
        raise ToolValidationError(f"Access to metadata host '{hostname}' is forbidden")
    if _is_noncanonical_ip_host(hostname):
        raise ToolValidationError(f"Non-canonical numeric/hex/octal host '{hostname}' is forbidden")

    try:
        port = parsed.port
    except ValueError as exc:
        raise ToolValidationError("URL contains an invalid port") from exc

    if hostname in {"localhost", "localhost.localdomain"}:
        if not (scheme == "http" and port in _ALLOWED_LOCAL_DEV_PORTS):
            raise ToolValidationError(
                f"Access to loopback host '{hostname}' is restricted to configured local preview ports"
            )

    try:
        literal_ip = ipaddress.ip_address(hostname.strip("[]"))
    except ValueError:
        literal_ip = None

    if literal_ip is not None:
        if _is_blocked_ip(literal_ip, scheme=scheme, port=port):
            raise ToolValidationError(f"Access to restricted IP address '{hostname}' is forbidden")
        return cleaned

    try:
        infos = socket.getaddrinfo(hostname, None, type=socket.SOCK_STREAM)
    except OSError:
        infos = []
    for info in infos:
        sockaddr = info[4]
        raw_ip = str(sockaddr[0]).split("%", 1)[0]
        try:
            resolved_ip = ipaddress.ip_address(raw_ip)
        except ValueError:
            continue
        if _is_blocked_ip(resolved_ip, scheme=scheme, port=port):
            raise ToolValidationError(
                f"Resolved address '{raw_ip}' for host '{hostname}' is forbidden"
            )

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

                async def _ssrf_route_guard(route: Any) -> None:
                    req_url = route.request.url
                    if req_url.startswith(("data:", "blob:", "about:")):
                        await route.continue_()
                        return
                    try:
                        validate_browser_url(req_url)
                    except ToolValidationError:
                        await route.abort("blockedbyclient")
                        return
                    await route.continue_()

                await page.route("**/*", _ssrf_route_guard)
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
        if not rel.lower().endswith(_ALLOWED_SCREENSHOT_SUFFIXES):
            raise ToolValidationError(
                f"Screenshot output_path must use an image extension ({', '.join(_ALLOWED_SCREENSHOT_SUFFIXES)})"
            )
        if not rel.lower().startswith(("shots/", "screenshots/", "artifacts/")):
            in_ws = bool(context.project_id) or (
                Path(context.workspace_root).resolve() != Path(context.repo_root).resolve()
            )
            enforce_agent_write_scope(context.agent_permissions, rel, in_project_workspace=in_ws)
        data = await self._backend.screenshot(
            safe_url,
            target,
            validated_input.full_page,
            int(validated_input.timeout_seconds * 1000),
        )
        if not target.parent.is_relative_to(Path(context.workspace_root).resolve()):
            raise ToolPermissionDeniedError("Screenshot target escapes workspace root")
        return BrowserScreenshotOutput(
            url=str(data["url"]),
            saved_path=rel,
            bytes=int(data.get("bytes", 0)),
        )
