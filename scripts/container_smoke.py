"""Exercise the synthetic HTTPS deployment through its TLS and Nginx proxies."""

from __future__ import annotations

import json
import os
import ssl
import sys
import threading
from http.cookies import SimpleCookie
from urllib.error import HTTPError
from urllib.request import Request, urlopen


def main() -> None:
    if len(sys.argv) == 3 and sys.argv[1] == "--check-record":
        origin = sys.argv[2].rstrip("/")
        token = os.environ.get("VIOLET_API_TOKEN", "")
        if not token:
            raise SystemExit("VIOLET_API_TOKEN is required")
        headers = {"Authorization": f"Bearer {token}"}
        for path in ("/health", "/agents"):
            with urlopen(origin + path, timeout=8) as response:
                assert response.status == 200
                if path == "/health":
                    assert json.loads(response.read())["status"] == "ok"
                else:
                    assert b'<div id="root">' in response.read()
        req = Request(origin + "/api/v1/orchestrator/context/phase12f-synthetic-recovery",
                      headers=headers)
        with urlopen(req, timeout=8) as response:
            body = response.read()
        assert b"violet-phase12f-synthetic-backup-restore-marker" in body
        print("PASS restored stack health, frontend routing, auth, and synthetic record")
        return

    if len(sys.argv) == 4 and sys.argv[1] == "--check-restart":
        origin = sys.argv[2].rstrip("/")
        tls = ssl.create_default_context(cafile=sys.argv[3])
        token = os.environ.get("VIOLET_API_TOKEN", "")
        if not token:
            raise SystemExit("VIOLET_API_TOKEN is required")
        # Cookie is stored beside the disposable certificate by the first run.
        session_path = os.environ.get("VIOLET_SMOKE_SESSION_FILE", "")
        if not session_path:
            raise SystemExit("VIOLET_SMOKE_SESSION_FILE is required")
        cookie = open(session_path, encoding="ascii").read()

        def check(path: str, *, bearer: bool = False):
            headers = {"Cookie": f"violet_session={cookie}"}
            if bearer:
                headers["Authorization"] = f"Bearer {token}"
            try:
                with urlopen(Request(origin + path, headers=headers), context=tls, timeout=8) as response:
                    return response.status, response.read()
            except HTTPError as exc:
                return exc.code, exc.read()

        status, _ = check("/api/v1/orchestrator/status")
        assert status == 401, f"pre-restart cookie was accepted after restart (HTTP {status})"
        status, body = check("/api/v1/orchestrator/status", bearer=True)
        assert status == 200 and b'"slots"' in body, "bearer auth failed after restart"
        status, body = check("/api/v1/orchestrator/context/phase12f-synthetic-recovery", bearer=True)
        assert status == 200 and b"violet-phase12f-synthetic-backup-restore-marker" in body
        print("PASS session revocation and synthetic SQLite record persistence after restart")
        return

    if len(sys.argv) not in {3, 4}:
        raise SystemExit("usage: container_smoke.py HTTPS_ORIGIN CA_CERT [SESSION_COOKIE_FILE], --check-restart HTTPS_ORIGIN CA_CERT, or --check-record HTTP_ORIGIN")
    origin = sys.argv[1].rstrip("/")
    token = os.environ.get("VIOLET_API_TOKEN", "")
    if not token:
        raise SystemExit("VIOLET_API_TOKEN is required")
    tls = ssl.create_default_context(cafile=sys.argv[2])

    def request(path: str, method: str = "GET", payload: object | None = None,
                *, cookie: str | None = None, csrf: str | None = None,
                origin_header: str | None = None, bearer: bool = False,
                timeout: float = 8.0):
        headers: dict[str, str] = {}
        body = None
        if payload is not None:
            body = json.dumps(payload).encode()
            headers["Content-Type"] = "application/json"
        if cookie:
            headers["Cookie"] = f"violet_session={cookie}"
        if csrf is not None:
            headers["X-Violet-CSRF"] = csrf
        if origin_header is not None:
            headers["Origin"] = origin_header
        if bearer:
            headers["Authorization"] = f"Bearer {token}"
        req = Request(origin + path, data=body, headers=headers, method=method)
        try:
            with urlopen(req, context=tls, timeout=timeout) as response:
                return response.status, response.headers, response.read()
        except HTTPError as exc:
            return exc.code, exc.headers, exc.read()

    def login() -> tuple[str, str]:
        status, headers, body = request(
            "/api/v1/auth/login", "POST", {"token": token},
            origin_header=origin,
        )
        assert status == 200, f"login returned HTTP {status}"
        cookie = SimpleCookie()
        cookie.load(headers.get("Set-Cookie", ""))
        morsel = cookie.get("violet_session")
        assert morsel is not None, "login did not issue a session cookie"
        assert morsel["secure"] and morsel["httponly"]
        assert morsel["samesite"].lower() == "strict"
        return morsel.value, json.loads(body)["csrf_token"]

    status, _, body = request("/health")
    assert status == 200 and json.loads(body)["status"] == "ok"
    status, _, body = request("/agents")
    assert status == 200 and b'<div id="root">' in body
    status, _, _ = request("/api/v1/orchestrator/status")
    assert status == 401, f"unauthenticated REST returned HTTP {status}"
    status, _, _ = request("/api/v1/auth/login", "POST", {"token": token},
                           origin_header="https://invalid.example.test")
    assert status == 403, f"invalid login Origin returned HTTP {status}"

    cookie, csrf = login()
    status, _, body = request("/api/v1/orchestrator/status", cookie=cookie)
    assert status == 200 and b'"slots"' in body, "cookie-authenticated REST failed"
    status, _, _ = request("/api/v1/orchestrator/status", bearer=True)
    assert status == 200, "bearer-authenticated REST failed"
    status, _, body = request("/api/v1/orchestrator/status")
    assert status == 401, "REST accepted a missing session"

    status, _, body = request("/api/v1/orchestrator/stream?once=true", cookie=cookie)
    assert status == 200 and b'"type": "snapshot"' in body

    # Hold a live stream open and verify logout revokes it through both proxies.
    stream_ready = threading.Event()
    stream_closed = threading.Event()
    stream_error: list[BaseException] = []

    def read_live_stream() -> None:
        try:
            req = Request(origin + "/api/v1/orchestrator/stream",
                          headers={"Cookie": f"violet_session={cookie}"})
            with urlopen(req, context=tls, timeout=12) as response:
                for line in response:
                    if line.startswith(b"data:"):
                        stream_ready.set()
                    if stream_closed.is_set():
                        break
        except BaseException as exc:  # captured for the parent thread
            stream_error.append(exc)
        finally:
            stream_closed.set()

    worker = threading.Thread(target=read_live_stream, daemon=True)
    worker.start()
    assert stream_ready.wait(6), "live SSE did not deliver its initial snapshot"
    status, _, _ = request("/api/v1/auth/logout", "POST", {}, cookie=cookie,
                           csrf="invalid", origin_header=origin)
    assert status == 403, f"invalid CSRF returned HTTP {status}"
    status, _, _ = request("/api/v1/auth/logout", "POST", {}, cookie=cookie,
                           csrf=csrf, origin_header=origin)
    assert status == 200, f"logout returned HTTP {status}"
    worker.join(timeout=5)
    assert not worker.is_alive(), "logout did not close the active SSE stream"
    assert not stream_error, f"active SSE request failed: {stream_error!r}"
    status, _, _ = request("/api/v1/orchestrator/status", cookie=cookie)
    assert status == 401, "logout did not revoke REST session"
    print("PASS HTTPS health, SPA routing, auth, secure cookie, CSRF, REST, SSE, and logout revocation")

    # Create one synthetic persistent record for restart and backup/restore checks.
    cookie, csrf = login()
    context_id = "phase12f-synthetic-recovery"
    marker = "violet-phase12f-synthetic-backup-restore-marker"
    status, _, body = request(
        f"/api/v1/orchestrator/context/{context_id}", "PUT",
        {"key": "recovery-marker", "value": {"marker": marker}},
        cookie=cookie, csrf=csrf, origin_header=origin,
    )
    assert status == 200, f"synthetic record creation returned HTTP {status}"
    status, _, body = request(f"/api/v1/orchestrator/context/{context_id}", cookie=cookie)
    assert status == 200 and marker.encode() in body
    if len(sys.argv) == 4:
        with open(sys.argv[3], "w", encoding="ascii") as session_file:
            session_file.write(cookie)
    print("PASS synthetic SQLite-backed record created and read through REST")


if __name__ == "__main__":
    main()
