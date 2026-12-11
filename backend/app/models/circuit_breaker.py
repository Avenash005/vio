"""Per-provider and per-model circuit breakers with single-flight HALF_OPEN probing."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Literal

from app.models.errors import (
    CircuitOpenError,
    ProviderAuthError,
    ProviderError,
    ProviderRateLimitError,
    ProviderResponseError,
    ProviderTimeoutError,
    ProviderUnavailableError,
)
from app.models.schemas import CircuitBreakerStatusSnapshot

CircuitState = Literal["closed", "open", "half_open"]


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def is_provider_failure_exception(exc: BaseException) -> bool:
    """Return True if an exception indicates a provider/model fault rather than user input error.

    Client-side validation errors (HTTP 400, 404, 422 via ProviderResponseError) do NOT trip
    provider circuit breakers. Timeouts, 429 rate limits, 5xx outages, connection errors, and
    auth failures DO count against health/circuit state.
    """
    if isinstance(exc, CircuitOpenError):
        return False
    if isinstance(
        exc,
        (ProviderUnavailableError, ProviderTimeoutError, ProviderRateLimitError, ProviderAuthError),
    ):
        return True
    if isinstance(exc, ProviderResponseError):
        if exc.status_code is not None and 400 <= exc.status_code < 500:
            return False
        # Uncoded ProviderResponseError (e.g., malformed JSON from upstream) counts as provider error.
        return True
    return isinstance(exc, ProviderError)


@dataclass
class _BreakerState:
    scope: Literal["provider", "model"]
    target_id: str
    provider_id: str
    model_id: str | None = None
    state: CircuitState = "closed"
    consecutive_failures: int = 0
    consecutive_rate_limits: int = 0
    failure_count: int = 0
    rate_limit_count: int = 0
    cooldown_until_mono: float = 0.0
    probe_in_flight: bool = False
    last_failure_reason: str | None = None
    opened_at_utc: str | None = None
    last_failure_at_utc: str | None = None
    last_success_at_utc: str | None = None

    def refresh_window(self, now_mono: float) -> CircuitState:
        if self.state == "open" and now_mono >= self.cooldown_until_mono:
            self.state = "half_open"
            self.probe_in_flight = False
        return self.state

    def to_snapshot(self, now_mono: float, cooldown_seconds: float) -> CircuitBreakerStatusSnapshot:
        effective_state = self.refresh_window(now_mono)
        remaining = (
            max(0.0, round(self.cooldown_until_mono - now_mono, 3))
            if effective_state == "open"
            else 0.0
        )
        return CircuitBreakerStatusSnapshot(
            scope=self.scope,
            target_id=self.target_id,
            provider_id=self.provider_id,
            model_id=self.model_id,
            state=effective_state,
            consecutive_failures=self.consecutive_failures,
            failure_count=self.failure_count,
            rate_limit_count=self.rate_limit_count,
            cooldown_seconds=cooldown_seconds,
            cooldown_remaining_seconds=remaining,
            probe_in_flight=self.probe_in_flight,
            last_failure_reason=self.last_failure_reason,
            opened_at_utc=self.opened_at_utc,
            last_failure_at_utc=self.last_failure_at_utc,
            last_success_at_utc=self.last_success_at_utc,
        )


@dataclass(frozen=True)
class ProbePermit:
    """Lease tracking single-flight HALF_OPEN probe ownership for an execution attempt."""

    provider_id: str
    model_id: str | None
    probe_keys: tuple[tuple[str, str], ...] = field(default_factory=tuple)


class CircuitBreakerRegistry:
    """Thread/async-safe registry managing per-provider and per-model circuit breakers."""

    def __init__(
        self,
        *,
        failure_threshold: int = 3,
        rate_limit_threshold: int = 2,
        cooldown_seconds: float = 30.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._failure_threshold = max(1, int(failure_threshold))
        self._rate_limit_threshold = max(1, int(rate_limit_threshold))
        self._cooldown_seconds = max(0.001, float(cooldown_seconds))
        self._clock = clock
        self._lock = asyncio.Lock()
        self._providers: dict[str, _BreakerState] = {}
        self._models: dict[str, _BreakerState] = {}

    @property
    def cooldown_seconds(self) -> float:
        return self._cooldown_seconds

    @staticmethod
    def _model_key(provider_id: str, model_id: str) -> str:
        return f"{provider_id}::{model_id}"

    def _get_provider_entry(self, provider_id: str) -> _BreakerState:
        entry = self._providers.get(provider_id)
        if entry is None:
            entry = _BreakerState(
                scope="provider",
                target_id=provider_id,
                provider_id=provider_id,
            )
            self._providers[provider_id] = entry
        return entry

    def _get_model_entry(self, provider_id: str, model_id: str) -> _BreakerState:
        key = self._model_key(provider_id, model_id)
        entry = self._models.get(key)
        if entry is None:
            entry = _BreakerState(
                scope="model",
                target_id=key,
                provider_id=provider_id,
                model_id=model_id,
            )
            self._models[key] = entry
        return entry

    def is_routable(
        self, provider_id: str, model_id: str | None = None
    ) -> tuple[bool, CircuitState, float, str | None]:
        """Non-mutating availability check for router scoring (does not claim HALF_OPEN probe)."""
        now_mono = self._clock()
        entries: list[_BreakerState] = []
        if provider_id in self._providers:
            entries.append(self._providers[provider_id])
        if model_id is not None:
            mkey = self._model_key(provider_id, model_id)
            if mkey in self._models:
                entries.append(self._models[mkey])

        for entry in entries:
            st = entry.refresh_window(now_mono)
            if st == "open":
                rem = max(0.0, round(entry.cooldown_until_mono - now_mono, 2))
                return (
                    False,
                    "open",
                    rem,
                    f"{entry.scope} '{entry.target_id}' circuit OPEN ({rem}s remaining)",
                )
            if st == "half_open" and entry.probe_in_flight:
                return (
                    False,
                    "half_open",
                    0.0,
                    f"{entry.scope} '{entry.target_id}' HALF_OPEN probe already in flight",
                )

        effective_state: CircuitState = "closed"
        for entry in entries:
            if entry.state == "half_open":
                effective_state = "half_open"
                break
        return True, effective_state, 0.0, None

    async def acquire(self, provider_id: str, model_id: str | None = None) -> ProbePermit:
        """Acquire execution permission or raise CircuitOpenError if OPEN or probe active."""
        async with self._lock:
            now_mono = self._clock()
            p_entry = self._get_provider_entry(provider_id)
            m_entry = self._get_model_entry(provider_id, model_id) if model_id else None
            entries = [p_entry, *([m_entry] if m_entry is not None else [])]

            # Check blockers before reserving any probe slot so we never leak half-claimed probes.
            for entry in entries:
                st = entry.refresh_window(now_mono)
                if st == "open":
                    rem = max(0.0, round(entry.cooldown_until_mono - now_mono, 3))
                    raise CircuitOpenError(
                        f"Circuit OPEN for {entry.scope} '{entry.target_id}' ({rem}s cooldown remaining)",
                        provider_id=provider_id,
                        model_id=model_id,
                        circuit_state="open",
                        cooldown_remaining_seconds=rem,
                    )
                if st == "half_open" and entry.probe_in_flight:
                    raise CircuitOpenError(
                        f"Circuit HALF_OPEN for {entry.scope} '{entry.target_id}': recovery probe already in flight",
                        provider_id=provider_id,
                        model_id=model_id,
                        circuit_state="half_open",
                        cooldown_remaining_seconds=0.0,
                    )

            claimed: list[tuple[str, str]] = []
            for entry in entries:
                if entry.state == "half_open":
                    entry.probe_in_flight = True
                    claimed.append((entry.scope, entry.target_id))

            return ProbePermit(
                provider_id=provider_id,
                model_id=model_id,
                probe_keys=tuple(claimed),
            )

    def _release_probe_unlocked(self, permit: ProbePermit | None) -> None:
        if permit is None:
            return
        for scope, target_id in permit.probe_keys:
            if scope == "provider":
                entry = self._providers.get(target_id)
            else:
                entry = self._models.get(target_id)
            if entry is not None:
                entry.probe_in_flight = False

    async def release_probe(self, permit: ProbePermit | None) -> None:
        """Release a claimed HALF_OPEN probe permit cleanly (e.g. upon cancellation)."""
        if permit is None or not permit.probe_keys:
            return
        async with self._lock:
            self._release_probe_unlocked(permit)

    async def record_success(
        self,
        provider_id: str,
        model_id: str | None = None,
        *,
        permit: ProbePermit | None = None,
    ) -> None:
        """Mark execution healthy; closes HALF_OPEN breakers and resets consecutive failures."""
        async with self._lock:
            now_utc = _utc_now_iso()
            entries = [self._get_provider_entry(provider_id)]
            if model_id is not None:
                entries.append(self._get_model_entry(provider_id, model_id))
            for entry in entries:
                entry.state = "closed"
                entry.consecutive_failures = 0
                entry.consecutive_rate_limits = 0
                entry.probe_in_flight = False
                entry.cooldown_until_mono = 0.0
                entry.last_success_at_utc = now_utc
            self._release_probe_unlocked(permit)

    async def record_failure(
        self,
        provider_id: str,
        model_id: str | None = None,
        *,
        error: BaseException,
        permit: ProbePermit | None = None,
    ) -> bool:
        """Record an error if provider-caused; return True if any breaker is now OPEN."""
        async with self._lock:
            self._release_probe_unlocked(permit)
            if not is_provider_failure_exception(error):
                return False

            now_mono = self._clock()
            now_utc = _utc_now_iso()
            is_rate_limit = isinstance(error, ProviderRateLimitError)
            reason = f"{type(error).__name__}: {str(error)[:240]}"

            opened_any = False
            entries = [self._get_provider_entry(provider_id)]
            if model_id is not None:
                entries.append(self._get_model_entry(provider_id, model_id))

            for entry in entries:
                cur_state = entry.refresh_window(now_mono)
                entry.failure_count += 1
                entry.consecutive_failures += 1
                if is_rate_limit:
                    entry.rate_limit_count += 1
                    entry.consecutive_rate_limits += 1
                else:
                    entry.consecutive_rate_limits = 0
                entry.last_failure_reason = reason
                entry.last_failure_at_utc = now_utc

                should_open = (
                    cur_state == "half_open"
                    or entry.consecutive_failures >= self._failure_threshold
                    or (is_rate_limit and entry.consecutive_rate_limits >= self._rate_limit_threshold)
                )
                if should_open:
                    entry.state = "open"
                    entry.probe_in_flight = False
                    entry.cooldown_until_mono = now_mono + self._cooldown_seconds
                    entry.opened_at_utc = now_utc
                    opened_any = True

            return opened_any

    async def snapshot_all(
        self,
    ) -> tuple[list[CircuitBreakerStatusSnapshot], list[CircuitBreakerStatusSnapshot]]:
        """Return (provider_snapshots, model_snapshots)."""
        async with self._lock:
            now_mono = self._clock()
            prov = [
                entry.to_snapshot(now_mono, self._cooldown_seconds)
                for _, entry in sorted(self._providers.items())
            ]
            mods = [
                entry.to_snapshot(now_mono, self._cooldown_seconds)
                for _, entry in sorted(self._models.items())
            ]
            return prov, mods

    async def reset(self, provider_id: str | None = None, model_id: str | None = None) -> None:
        async with self._lock:
            if provider_id is None and model_id is None:
                self._providers.clear()
                self._models.clear()
                return
            if provider_id is not None and model_id is None:
                self._providers.pop(provider_id, None)
                prefix = f"{provider_id}::"
                for k in [key for key in self._models if key.startswith(prefix)]:
                    self._models.pop(k, None)
                return
            if provider_id is not None and model_id is not None:
                self._models.pop(self._model_key(provider_id, model_id), None)
