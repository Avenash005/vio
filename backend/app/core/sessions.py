"""Process-local, revocable sessions for the single-operator browser dashboard."""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import secrets
import threading
import time


@dataclass(frozen=True)
class OperatorSession:
    csrf_token: str
    expires_at: float


class OperatorSessionStore:
    """Bounded in-memory sessions and login-attempt accounting."""

    def __init__(self, *, ttl_seconds: int = 8 * 60 * 60, max_attempts: int = 10,
                 window_seconds: int = 15 * 60, max_clients: int = 2048) -> None:
        self.ttl_seconds = ttl_seconds
        self.max_attempts = max_attempts
        self.window_seconds = window_seconds
        self.max_clients = max_clients
        self._sessions: dict[str, OperatorSession] = {}
        self._attempts: dict[str, list[float]] = {}
        self._lock = threading.RLock()

    @staticmethod
    def _key(value: str) -> str:
        return hashlib.sha256(value.encode("utf-8")).hexdigest()

    def issue(self) -> tuple[str, OperatorSession]:
        now = time.monotonic()
        raw_id = secrets.token_urlsafe(32)
        session = OperatorSession(secrets.token_urlsafe(32), now + self.ttl_seconds)
        with self._lock:
            self._prune(now)
            self._sessions[self._key(raw_id)] = session
        return raw_id, session

    def get(self, raw_id: str | None) -> OperatorSession | None:
        if not raw_id:
            return None
        key = self._key(raw_id)
        with self._lock:
            session = self._sessions.get(key)
            if session is None:
                return None
            if session.expires_at <= time.monotonic():
                self._sessions.pop(key, None)
                return None
            return session

    def revoke(self, raw_id: str | None) -> None:
        if raw_id:
            with self._lock:
                self._sessions.pop(self._key(raw_id), None)

    def allow_attempt(self, client: str) -> bool:
        now = time.monotonic()
        with self._lock:
            self._prune(now)
            if client not in self._attempts and len(self._attempts) >= self.max_clients:
                return False
            recent = [stamp for stamp in self._attempts.get(client, []) if now - stamp < self.window_seconds]
            self._attempts[client] = recent
            if len(recent) >= self.max_attempts:
                return False
            recent.append(now)
            return True

    def _prune(self, now: float) -> None:
        self._sessions = {key: value for key, value in self._sessions.items() if value.expires_at > now}
        self._attempts = {
            key: [stamp for stamp in values if now - stamp < self.window_seconds]
            for key, values in self._attempts.items()
            if any(now - stamp < self.window_seconds for stamp in values)
        }
