"""Deterministic, network-free regression tests for HTTP MCP destination policy."""

from __future__ import annotations

import asyncio
import ssl
from typing import Any

import httpcore
import httpx
import pytest

import app.tools.mcp as mcp_module
from app.tools.errors import ToolExecutionError, ToolValidationError
from app.tools.mcp import HttpMCPTransport, _PinnedMCPHTTPTransport, _PinnedNetworkBackend


async def _resolve_public(_host: str, _port: int, _timeout: float) -> list[str]:
    return ["93.184.216.34"]


@pytest.mark.parametrize("scheme", ["http", "https"])
async def test_http_mcp_permits_public_destinations_and_keeps_http_compatibility(
    scheme: str,
) -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": {"ok": True}})

    mcp = HttpMCPTransport(
        f"{scheme}://docs.example.test/mcp",
        transport=httpx.MockTransport(handler),
        resolver=_resolve_public,
    )
    assert await mcp.request("tools/list") == {"ok": True}
    assert len(seen) == 1
    assert seen[0].url.host == "docs.example.test"


@pytest.mark.parametrize(
    "url",
    [
        "file:///etc/passwd",
        "ftp://docs.example.test/mcp",
        "http:///missing-host",
        "https://user:pass@docs.example.test/mcp",
        "http://169.254.169.254/latest/meta-data/",
        "http://169.254.170.2/credentials",
        "http://metadata.google.internal/",
        "http://[fd00:ec2::254]/",
        "http://2130706433/",
        "https://docs.example.test:0/mcp",
    ],
)
def test_http_mcp_rejects_malformed_credentials_metadata_and_noncanonical_urls(url: str) -> None:
    with pytest.raises(ToolValidationError):
        HttpMCPTransport(url)


@pytest.mark.parametrize(
    "addresses",
    [
        ["127.0.0.1"],
        ["10.0.0.7"],
        ["172.16.0.1"],
        ["192.168.1.2"],
        ["169.254.1.2"],
        ["0.0.0.0"],
        ["224.0.0.1"],
        ["240.0.0.1"],
        ["100.64.0.1"],
        ["::"],
        ["::1"],
        ["fc00::1"],
        ["fe80::1"],
        ["ff02::1"],
        ["::ffff:127.0.0.1"],
        ["::ffff:169.254.169.254"],
        ["93.184.216.34", "10.1.2.3"],
        ["93.184.216.34", "fd00::1"],
    ],
)
async def test_http_mcp_rejects_nonpublic_and_mixed_dns_results(addresses: list[str]) -> None:
    called = False

    async def resolver(_host: str, _port: int, _timeout: float) -> list[str]:
        return addresses

    def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal called
        called = True
        return httpx.Response(200, json={"result": {}})

    mcp = HttpMCPTransport(
        "https://public-looking.example.test/mcp",
        transport=httpx.MockTransport(handler),
        resolver=resolver,
    )
    with pytest.raises(ToolValidationError, match="unauthorized address"):
        await mcp.request("tools/list")
    assert called is False


async def test_http_mcp_fails_closed_on_dns_error_and_empty_results() -> None:
    called = False

    async def failed_resolver(_host: str, _port: int, _timeout: float) -> list[str]:
        raise ToolValidationError("simulated resolver failure")

    async def empty_resolver(_host: str, _port: int, _timeout: float) -> list[str]:
        return []

    def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal called
        called = True
        return httpx.Response(200, json={"result": {}})

    for resolver in (failed_resolver, empty_resolver):
        mcp = HttpMCPTransport(
            "https://public-looking.example.test/mcp",
            transport=httpx.MockTransport(handler),
            resolver=resolver,
        )
        with pytest.raises(ToolValidationError):
            await mcp.request("tools/list")
    assert called is False


async def test_http_mcp_fails_closed_when_dns_resolution_times_out(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def stalled_getaddrinfo(*_args: Any, **_kwargs: Any) -> list[Any]:
        await asyncio.Event().wait()

    loop = asyncio.get_running_loop()
    monkeypatch.setattr(loop, "getaddrinfo", stalled_getaddrinfo)
    with pytest.raises(ToolValidationError, match="DNS resolution failed"):
        await mcp_module._resolve_mcp_host("slow.example.test", 443, 0.001)


async def test_http_mcp_does_not_follow_redirects() -> None:
    requests: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(str(request.url))
        return httpx.Response(302, headers={"Location": "http://127.0.0.1:8010/private"})

    mcp = HttpMCPTransport(
        "https://public.example.test/mcp",
        transport=httpx.MockTransport(handler),
        resolver=_resolve_public,
    )
    with pytest.raises(ToolExecutionError, match="redirects are not permitted"):
        await mcp.request("tools/list")
    assert len(requests) == 1


class _RecordingNetworkBackend:
    def __init__(self) -> None:
        self.hosts: list[str] = []

    async def connect_tcp(self, host: str, port: int, **_kwargs: Any) -> object:
        self.hosts.append(host)
        return object()

    async def sleep(self, _seconds: float) -> None:
        return None


async def test_http_mcp_pins_connect_to_validated_ip_and_preserves_tls_verification() -> None:
    # Simulate DNS returning a public address, then a later rebinding attempt.
    # The connection backend is only given the validated pin, never the hostname.
    changing_dns_answers = [["93.184.216.34"], ["127.0.0.1"]]
    resolver_calls = 0

    async def resolver(_host: str, _port: int, _timeout: float) -> list[str]:
        nonlocal resolver_calls
        answer = changing_dns_answers[min(resolver_calls, 1)]
        resolver_calls += 1
        return answer

    mcp = HttpMCPTransport(
        "https://public.example.test/mcp",
        transport=httpx.MockTransport(
            lambda _request: httpx.Response(200, json={"result": {}})
        ),
        resolver=resolver,
    )
    await mcp.request("tools/list")
    assert resolver_calls == 1

    delegate = _RecordingNetworkBackend()
    pinned_backend = _PinnedNetworkBackend(
        delegate, "public.example.test", 443, ["93.184.216.34"]
    )
    await pinned_backend.connect_tcp("public.example.test", 443)
    assert delegate.hosts == ["93.184.216.34"]
    with pytest.raises(httpcore.ConnectError, match="origin changed"):
        await pinned_backend.connect_tcp("public.example.test", 80)

    transport = _PinnedMCPHTTPTransport(
        "public.example.test", 443, ["93.184.216.34"]
    )
    context = transport._pool._ssl_context
    assert context.check_hostname is True
    assert context.verify_mode == ssl.CERT_REQUIRED
    actual_backend = transport._pool._network_backend
    recorder = _RecordingNetworkBackend()
    actual_backend._delegate = recorder
    await actual_backend.connect_tcp("public.example.test", 443)
    assert recorder.hosts == ["93.184.216.34"]
    assert resolver_calls == 1  # no second DNS lookup occurs between validation and connect
    await transport.aclose()


async def test_http_mcp_ignores_environment_proxy_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:8888")
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:8888")
    monkeypatch.setenv("ALL_PROXY", "socks5://127.0.0.1:9999")
    original_client = httpx.AsyncClient
    captured: dict[str, Any] = {}

    def capture_client(**kwargs: Any) -> httpx.AsyncClient:
        captured.update(kwargs)
        return original_client(**kwargs)

    monkeypatch.setattr(mcp_module.httpx, "AsyncClient", capture_client)
    client = HttpMCPTransport(
        "https://public.example.test/mcp",
        transport=httpx.MockTransport(
            lambda _request: httpx.Response(200, json={"result": {}})
        ),
        resolver=_resolve_public,
    )
    await client.request("tools/list")
    assert captured["trust_env"] is False
    assert captured["follow_redirects"] is False


async def test_production_pinned_transport_rejects_unvalidated_origin() -> None:
    with pytest.raises(ToolValidationError, match="validated public destination pins"):
        _PinnedMCPHTTPTransport("public.example.test", 443, ["127.0.0.1"])
    transport = _PinnedMCPHTTPTransport(
        "public.example.test", 443, ["93.184.216.34"]
    )
    backend = transport._pool._network_backend
    assert isinstance(backend, _PinnedNetworkBackend)
    with pytest.raises(httpcore.ConnectError, match="origin changed"):
        await backend.connect_tcp("rebound.example.test", 443)
    await transport.aclose()
