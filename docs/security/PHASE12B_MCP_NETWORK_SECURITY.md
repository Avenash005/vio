# Phase 12B — MCP HTTP Network Security

**Project:** Violet Orchestrator  
**Scope:** HTTP MCP URL parsing, DNS policy, connection destination pinning, proxy behavior, redirects, and configured local MCP compatibility.

## Request lifecycle and trust boundary

`MCPManager` reads operator-owned server definitions from `config/mcp.yaml`. During `discover_server`, it resolves an HTTP server to `HttpMCPTransport`, which sends `initialize`, `tools/list`, and later `tools/call` JSON-RPC requests. Discovered tools are then exposed through `MCPProxyTool`, which retains the existing agent allowlist, read-only name policy, GitHub write guard, schema validation, `ToolExecutor` permission checks, and approval gates.

The MCP server URL is configuration-controlled; agent input selects a discovered tool and its arguments, not the HTTP destination. Configuration remains trusted policy and must not be writable by agents. HTTP destinations cross the backend's outbound network boundary and are treated as SSRF-sensitive.

## Implemented HTTP MCP policy

- Accept only syntactically valid HTTP or HTTPS URLs with a hostname and port in `1..65535`; reject control characters, fragments, embedded credentials, metadata hostnames, and non-canonical numeric IPv4 spellings.
- Resolve domain names asynchronously with the request timeout. DNS errors, timeouts, and empty results fail closed.
- Validate every unique resolved address. The destination is accepted only when all addresses are globally routable unicast. This rejects loopback, private, link-local, unspecified, multicast, reserved, shared address space, metadata addresses, and IPv4-mapped IPv6 forms of restricted addresses. A mixed public/private answer is rejected as a whole.
- For each request, create a fresh HTTP transport and pin TCP connection establishment to the first validated numeric address. The original URL hostname remains unchanged, preserving TLS SNI and certificate hostname verification. No DNS lookup occurs between validation and socket connect.
- Disable environment proxy discovery (`trust_env=False`) on both the client and transport, set no proxy, disable automatic redirects, and reject 3xx responses. Keep the existing 2 MiB response limit.
- The HTTPX API does not expose a public network-backend injection point. Pinning therefore uses the current HTTPX/HTTPCore connection-pool backend hook. Construction fails closed if the expected hook is unavailable. HTTPX/HTTPCore upgrades require rerunning the regression tests.

## Local MCP compatibility

Current local integrations in `config/mcp.yaml` use `stdio` or the built-in `in_memory` transport. Context7 is the only configured HTTP MCP endpoint and is disabled by default. No local HTTP MCP exception has been added. Operators needing a local MCP service should use `stdio` or `in_memory`; any future local HTTP requirement needs a separate, narrowly scoped operator policy review. Agent-controlled destination exceptions are not supported.

## Regression evidence

`backend/tests/test_mcp_network_security.py` uses mocked DNS answers, HTTPX `MockTransport`, and a recording network backend; it performs no live network probes. The suite covers public HTTP/HTTPS, malformed URLs, credentials, metadata and mapped addresses, private/local/reserved/multicast IPs, mixed DNS answers, resolver failure and timeout, redirects, proxy environment variables, TLS verification, and pinned connect host behavior. Existing `test_mcp.py` and the Phase 12 WS5 MCP/GitHub security test cover MCP transport compatibility and existing tool permissions.

Executed verification:

- Targeted MCP/security tests: `python -m pytest backend\tests\test_mcp.py backend\tests\test_mcp_network_security.py backend\tests\test_ws5_security_hardening.py::test_llm_tool_validation_mcp_ssrf_and_github_write_guard -c backend\pytest.ini -q --basetemp=workspace\phase12b-mcp-final3 -p no:cacheprovider` — **39 passed**.
- Full backend suite: `python -m pytest backend\tests -c backend\pytest.ini -q --basetemp=workspace\phase12b-backend-verified -p no:cacheprovider` — **136 passed**.
- Frontend tests: `npm test -- --run` — **4 files, 7 tests passed**.
- Frontend production build: `npm run build` — **succeeded**. Vite reported the existing ~731 kB minified JS chunk advisory.
- `git diff --check` — passed.

The backend suite emitted one Starlette/httpx TestClient deprecation warning. All HTTP/DNS security tests use mocked DNS answers, mocked HTTP transport, and a recording network backend; no live AI provider or external/internal endpoint was contacted.

## Remaining limitations

- Publicly classified addresses may be routed to private infrastructure by an operator-controlled VPN, NAT, or service mesh beyond the backend's peer socket.
- The connection pinning integration depends on an HTTPCore implementation detail. The current installed client versions are tested; the broad dependency range is not a guarantee for all future versions. Missing hooks fail closed, and dependency updates require verification.
- Local HTTP MCP servers are intentionally unsupported by default; local execution remains available via the existing stdio and in-process transports.
