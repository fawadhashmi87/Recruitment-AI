"""
AtcoGenie AI Engine - Database Resilience Policies

Implements per-source resilience with:
- Circuit breaker
- Retry (transient failures only)
- Timeout
- Bulkhead (reject-fast semaphore)
"""

from __future__ import annotations

import asyncio
import random
import time
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Literal

import pyodbc

from app.config import Settings
from app.logging_config import get_logger

logger = get_logger(__name__)


class DatabaseTimeoutError(TimeoutError):
    def __init__(self, source: str, op_name: str, timeout_seconds: float):
        super().__init__(
            f"Database operation timed out for source '{source}' on '{op_name}' "
            f"after {timeout_seconds:.1f}s"
        )
        self.source = source
        self.op_name = op_name
        self.timeout_seconds = timeout_seconds


class CircuitOpenError(RuntimeError):
    def __init__(self, source: str, op_name: str, retry_after_seconds: float):
        super().__init__(
            f"Circuit is open for source '{source}' on '{op_name}'. "
            f"Retry after {retry_after_seconds:.1f}s"
        )
        self.source = source
        self.op_name = op_name
        self.retry_after_seconds = retry_after_seconds


class BulkheadRejectedError(RuntimeError):
    def __init__(self, source: str, op_name: str, limit: int):
        super().__init__(
            f"Bulkhead limit reached for source '{source}' on '{op_name}' "
            f"(max in-flight: {limit})"
        )
        self.source = source
        self.op_name = op_name
        self.limit = limit


CircuitState = Literal["closed", "open", "half-open"]


@dataclass
class CircuitBreakerState:
    state: CircuitState = "closed"
    failure_count: int = 0
    opened_at_monotonic: float | None = None
    half_open_probe_in_flight: bool = False


@dataclass
class SourceResilienceState:
    circuit: CircuitBreakerState
    semaphore: asyncio.Semaphore
    bulkhead_limit: int
    inflight: int = 0
    inflight_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    circuit_lock: asyncio.Lock = field(default_factory=asyncio.Lock)


class DatabaseResilienceController:
    def __init__(self, settings: Settings):
        self.settings = settings
        self.timeout_seconds = float(max(1, settings.db_op_timeout_seconds))
        self.retry_attempts = int(max(0, settings.db_retry_attempts))
        self.retry_base_delay_ms = int(max(1, settings.db_retry_base_delay_ms))
        self.circuit_failure_threshold = int(max(1, settings.db_circuit_failure_threshold))
        self.circuit_open_seconds = int(max(1, settings.db_circuit_open_seconds))
        self.bulkhead_limit = int(max(1, settings.db_bulkhead_max_inflight_per_source))

        self._states: dict[str, SourceResilienceState] = {}
        self._states_lock = asyncio.Lock()

    async def _get_state(self, source: str) -> SourceResilienceState:
        key = source.strip().lower()
        async with self._states_lock:
            state = self._states.get(key)
            if state is None:
                state = SourceResilienceState(
                    circuit=CircuitBreakerState(),
                    semaphore=asyncio.Semaphore(self.bulkhead_limit),
                    bulkhead_limit=self.bulkhead_limit,
                )
                self._states[key] = state
            return state

    async def run(
        self,
        *,
        source: str,
        op_name: str,
        operation: Callable[[], Awaitable[Any]],
        enable_circuit: bool = True,
        enable_retry: bool = True,
        enable_timeout: bool = True,
        enable_bulkhead: bool = True,
    ) -> Any:
        state = await self._get_state(source)
        if enable_circuit:
            await self._before_circuit_call(source=source, op_name=op_name, state=state)
        if enable_bulkhead:
            await self.acquire_bulkhead(source=source, op_name=op_name)

        try:
            total_attempts = 1 + (self.retry_attempts if enable_retry else 0)
            attempt = 1
            while True:
                try:
                    if enable_timeout:
                        result = await self.run_with_timeout(
                            source=source,
                            op_name=op_name,
                            awaitable=operation(),
                        )
                    else:
                        result = await operation()

                    if enable_circuit:
                        await self._record_success(source=source, op_name=op_name, state=state)
                    return result
                except DatabaseTimeoutError:
                    if enable_circuit:
                        await self._record_failure(source=source, op_name=op_name, state=state)
                    raise
                except Exception as exc:
                    should_retry = (
                        enable_retry
                        and attempt < total_attempts
                        and self._is_transient_error(exc)
                    )
                    if should_retry:
                        delay = self._retry_delay_seconds(attempt)
                        logger.warning(
                            "db_resilience_retry",
                            source=source,
                            op=op_name,
                            attempt=attempt,
                            total_attempts=total_attempts,
                            delay_ms=int(delay * 1000),
                            error=str(exc),
                        )
                        await asyncio.sleep(delay)
                        attempt += 1
                        continue

                    if enable_circuit:
                        await self._record_failure(source=source, op_name=op_name, state=state)
                    raise
        finally:
            if enable_bulkhead:
                await self.release_bulkhead(source=source)

    async def run_with_timeout(
        self,
        *,
        source: str,
        op_name: str,
        awaitable: Awaitable[Any],
    ) -> Any:
        try:
            return await asyncio.wait_for(awaitable, timeout=self.timeout_seconds)
        except asyncio.TimeoutError as exc:
            logger.warning(
                "db_resilience_timeout",
                source=source,
                op=op_name,
                timeout_s=self.timeout_seconds,
            )
            raise DatabaseTimeoutError(source, op_name, self.timeout_seconds) from exc

    async def acquire_bulkhead(self, *, source: str, op_name: str):
        state = await self._get_state(source)
        try:
            await asyncio.wait_for(state.semaphore.acquire(), timeout=0.001)
        except asyncio.TimeoutError as exc:
            logger.warning(
                "db_resilience_bulkhead_reject",
                source=source,
                op=op_name,
                inflight=state.inflight,
                limit=state.bulkhead_limit,
            )
            raise BulkheadRejectedError(source, op_name, state.bulkhead_limit) from exc

        async with state.inflight_lock:
            state.inflight += 1

    async def release_bulkhead(self, *, source: str):
        state = await self._get_state(source)
        state.semaphore.release()
        async with state.inflight_lock:
            state.inflight = max(0, state.inflight - 1)

    async def get_source_snapshot(self, source: str) -> dict[str, Any]:
        state = await self._get_state(source)
        async with state.circuit_lock:
            circuit_state = state.circuit.state
            failure_count = state.circuit.failure_count
            opened_at = state.circuit.opened_at_monotonic
        async with state.inflight_lock:
            inflight = state.inflight

        if opened_at is None:
            open_for_seconds = 0.0
        else:
            open_for_seconds = max(0.0, time.monotonic() - opened_at)

        return {
            "circuit_state": circuit_state,
            "failure_count": failure_count,
            "inflight": inflight,
            "bulkhead_limit": state.bulkhead_limit,
            "open_for_seconds": round(open_for_seconds, 3),
        }

    def _is_transient_error(self, exc: Exception) -> bool:
        if isinstance(exc, DatabaseTimeoutError):
            return False
        if isinstance(exc, (ConnectionError, OSError, asyncio.TimeoutError)):
            return True
        if isinstance(exc, (pyodbc.OperationalError, pyodbc.InterfaceError)):
            return True

        msg = str(exc).lower()
        transient_keywords = (
            "timeout",
            "timed out",
            "connection reset",
            "connection failed",
            "communication link failure",
            "temporarily unavailable",
            "deadlock",
            "transport-level error",
        )
        return any(k in msg for k in transient_keywords)

    def _retry_delay_seconds(self, attempt: int) -> float:
        base = self.retry_base_delay_ms / 1000.0
        jitter = random.uniform(0.0, base * 0.15)
        return base * (2 ** (attempt - 1)) + jitter

    async def _before_circuit_call(
        self,
        *,
        source: str,
        op_name: str,
        state: SourceResilienceState,
    ):
        async with state.circuit_lock:
            now = time.monotonic()
            circuit = state.circuit

            if circuit.state == "open":
                opened_at = circuit.opened_at_monotonic or now
                elapsed = now - opened_at
                if elapsed >= self.circuit_open_seconds:
                    circuit.state = "half-open"
                    circuit.half_open_probe_in_flight = False
                    logger.info("db_resilience_circuit_half_open", source=source, op=op_name)
                else:
                    retry_after = self.circuit_open_seconds - elapsed
                    raise CircuitOpenError(source, op_name, max(0.0, retry_after))

            if circuit.state == "half-open":
                if circuit.half_open_probe_in_flight:
                    raise CircuitOpenError(source, op_name, float(self.circuit_open_seconds))
                circuit.half_open_probe_in_flight = True

    async def _record_success(
        self,
        *,
        source: str,
        op_name: str,
        state: SourceResilienceState,
    ):
        async with state.circuit_lock:
            circuit = state.circuit
            was_half_open = circuit.state == "half-open"
            circuit.state = "closed"
            circuit.failure_count = 0
            circuit.opened_at_monotonic = None
            circuit.half_open_probe_in_flight = False
            if was_half_open:
                logger.info("db_resilience_circuit_close", source=source, op=op_name)

    async def _record_failure(
        self,
        *,
        source: str,
        op_name: str,
        state: SourceResilienceState,
    ):
        async with state.circuit_lock:
            circuit = state.circuit
            now = time.monotonic()

            if circuit.state == "half-open":
                circuit.state = "open"
                circuit.failure_count = self.circuit_failure_threshold
                circuit.opened_at_monotonic = now
                circuit.half_open_probe_in_flight = False
                logger.warning(
                    "db_resilience_circuit_open",
                    source=source,
                    op=op_name,
                    reason="half_open_probe_failed",
                )
                return

            if circuit.state == "closed":
                circuit.failure_count += 1
                if circuit.failure_count >= self.circuit_failure_threshold:
                    circuit.state = "open"
                    circuit.opened_at_monotonic = now
                    circuit.half_open_probe_in_flight = False
                    logger.warning(
                        "db_resilience_circuit_open",
                        source=source,
                        op=op_name,
                        reason="failure_threshold_reached",
                        failures=circuit.failure_count,
                    )
