#!/usr/bin/env python3
"""Generic rate limiter and circuit breaker for Finley API calls.

Token bucket algorithm, exponential backoff, quota tracking.
Singletons for OpenAI pre-wired to production-safe defaults.

Usage:
    async with get_openai_limiter().acquire():
        response = await client.responses.create(...)

    cb = get_openai_circuit_breaker()
    if cb.allow_request():
        try:
            ...
            cb.record_success()
        except Exception as e:
            cb.record_failure(e)
            raise
    else:
        raise CircuitBreakerOpen(...)
"""

import asyncio
import time
import threading
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass, field
from typing import Optional

from .Logger import log


@dataclass
class QuotaTracker:
    hourly_limit: int = 10000
    daily_limit: int = 100000
    hourly_count: int = 0
    daily_count: int = 0
    hour_start: float = field(default_factory=time.monotonic)
    day_start: float = field(default_factory=time.monotonic)

    def check_and_increment(self) -> tuple[bool, str]:
        now = time.monotonic()
        if now - self.hour_start > 3600:
            self.hourly_count = 0
            self.hour_start = now
        if now - self.day_start > 86400:
            self.daily_count = 0
            self.day_start = now
        if self.hourly_count >= self.hourly_limit:
            return False, f"hourly_limit ({self.hourly_limit})"
        if self.daily_count >= self.daily_limit:
            return False, f"daily_limit ({self.daily_limit})"
        self.hourly_count += 1
        self.daily_count += 1
        return True, ""

    @property
    def status(self) -> str:
        return f"hourly={self.hourly_count}/{self.hourly_limit}, daily={self.daily_count}/{self.daily_limit}"


class RateLimiter:
    def __init__(
        self,
        name: str,
        requests_per_second: float = 10.0,
        requests_per_minute: float = 500.0,
        hourly_limit: int = 10000,
        daily_limit: int = 100000,
        initial_backoff: float = 60.0,
        max_backoff: float = 600.0,
    ) -> None:
        self.name = name
        self._min_interval = max(
            1.0 / requests_per_second if requests_per_second > 0 else 0,
            60.0 / requests_per_minute if requests_per_minute > 0 else 0,
        )
        self._lock = threading.Lock()
        self._async_lock = asyncio.Lock()
        self._last_request = 0.0
        self._request_count = 0
        self._quota = QuotaTracker(hourly_limit=hourly_limit, daily_limit=daily_limit)
        self._backoff_until = 0.0
        self._backoff_seconds = initial_backoff
        self._initial_backoff = initial_backoff
        self._max_backoff = max_backoff

    @property
    def quota_status(self) -> str:
        return self._quota.status

    @property
    def request_count(self) -> int:
        return self._request_count

    def _wait_time(self) -> float:
        now = time.monotonic()
        if now < self._backoff_until:
            return self._backoff_until - now
        elapsed = now - self._last_request
        if elapsed < self._min_interval:
            return self._min_interval - elapsed
        return 0.0

    def handle_rate_limit_error(self, retry_after: Optional[float] = None) -> None:
        if retry_after:
            self._backoff_seconds = retry_after
        else:
            self._backoff_seconds = min(self._backoff_seconds * 2, self._max_backoff)
        self._backoff_until = time.monotonic() + self._backoff_seconds
        log.warning(f"[{self.name}] Rate limited — backing off {self._backoff_seconds:.0f}s")

    def reset_backoff(self) -> None:
        self._backoff_seconds = self._initial_backoff

    @contextmanager
    def acquire_sync(self):
        with self._lock:
            wait = self._wait_time()
            if wait > 0:
                time.sleep(wait)
            allowed, reason = self._quota.check_and_increment()
            if not allowed:
                raise RateLimitExceeded(f"[{self.name}] Quota exceeded: {reason}")
            self._last_request = time.monotonic()
            self._request_count += 1
        try:
            yield
            self.reset_backoff()
        except Exception as e:
            error_str = str(e).lower()
            if "429" in error_str or "rate limit" in error_str or "too many requests" in error_str:
                retry_after = None
                if hasattr(e, "response") and hasattr(e.response, "headers"):
                    try:
                        retry_after = float(e.response.headers.get("retry-after"))
                    except (TypeError, ValueError):
                        pass
                self.handle_rate_limit_error(retry_after)
            raise

    @asynccontextmanager
    async def acquire(self):
        async with self._async_lock:
            wait = self._wait_time()
            if wait > 0:
                await asyncio.sleep(wait)
            allowed, reason = self._quota.check_and_increment()
            if not allowed:
                raise RateLimitExceeded(f"[{self.name}] Quota exceeded: {reason}")
            self._last_request = time.monotonic()
            self._request_count += 1
        try:
            yield
            self.reset_backoff()
        except Exception as e:
            error_str = str(e).lower()
            if "429" in error_str or "rate limit" in error_str or "too many requests" in error_str:
                retry_after = None
                if hasattr(e, "response") and hasattr(e.response, "headers"):
                    try:
                        retry_after = float(e.response.headers.get("retry-after"))
                    except (TypeError, ValueError):
                        pass
                self.handle_rate_limit_error(retry_after)
            raise


class RateLimitExceeded(Exception):
    pass


class CircuitBreakerOpen(Exception):
    pass


class CircuitBreaker:
    CLOSED = "closed"
    OPEN = "open"
    HALF_OPEN = "half_open"

    def __init__(
        self,
        name: str,
        failure_threshold: int = 5,
        reset_timeout: float = 300.0,
        half_open_max_calls: int = 3,
    ) -> None:
        self.name = name
        self.failure_threshold = failure_threshold
        self.reset_timeout = reset_timeout
        self.half_open_max_calls = half_open_max_calls
        self._state = self.CLOSED
        self._failure_count = 0
        self._success_count = 0
        self._last_failure_time = 0.0
        self._opened_at = 0.0
        self._half_open_calls = 0
        self._lock = threading.Lock()

    @property
    def state(self) -> str:
        with self._lock:
            self._check_state_transition()
            return self._state

    @property
    def is_open(self) -> bool:
        return self.state == self.OPEN

    @property
    def stats(self) -> dict:
        with self._lock:
            return {
                "name": self.name,
                "state": self._state,
                "failure_count": self._failure_count,
                "success_count": self._success_count,
            }

    def _check_state_transition(self) -> None:
        if self._state == self.OPEN:
            if time.monotonic() - self._opened_at >= self.reset_timeout:
                self._state = self.HALF_OPEN
                self._half_open_calls = 0

    def allow_request(self) -> bool:
        with self._lock:
            self._check_state_transition()
            if self._state == self.CLOSED:
                return True
            if self._state == self.HALF_OPEN:
                if self._half_open_calls < self.half_open_max_calls:
                    self._half_open_calls += 1
                    return True
                return False
            return False

    def record_success(self) -> None:
        with self._lock:
            self._success_count += 1
            if self._state == self.HALF_OPEN:
                self._state = self.CLOSED
                self._failure_count = 0
                self._half_open_calls = 0
            elif self._state == self.CLOSED:
                self._failure_count = 0

    def record_failure(self, error: Optional[Exception] = None) -> None:
        with self._lock:
            self._failure_count += 1
            self._last_failure_time = time.monotonic()
            err_suffix = f": {type(error).__name__}: {error}" if error else ""
            if self._state == self.HALF_OPEN:
                self._state = self.OPEN
                self._opened_at = time.monotonic()
                log.warning(f"[{self.name}] Circuit breaker → OPEN (failed in half-open){err_suffix}")
            elif self._state == self.CLOSED and self._failure_count >= self.failure_threshold:
                self._state = self.OPEN
                self._opened_at = time.monotonic()
                log.warning(f"[{self.name}] Circuit breaker → OPEN after {self._failure_count} failures{err_suffix}")

    def reset(self) -> None:
        with self._lock:
            self._state = self.CLOSED
            self._failure_count = 0
            self._success_count = 0
            self._half_open_calls = 0
            self._opened_at = 0.0


def is_transient_error(error: Exception) -> bool:
    error_str = str(error).lower()
    error_type = type(error).__name__.lower()
    if any(p in error_str for p in ("timeout", "timed out", "connection", "network", "429", "500", "502", "503", "504", "rate limit", "too many requests")):
        return True
    if any(t in error_type for t in ("timeout", "connection", "network", "oserror", "ioerror")):
        return True
    if hasattr(error, "response"):
        status = getattr(error.response, "status_code", None)
        if status and (status == 429 or status >= 500):
            return True
    return False


# ── Singletons ────────────────────────────────────────────────────────────────

_openai_limiter: Optional[RateLimiter] = None
_openai_circuit_breaker: Optional[CircuitBreaker] = None


def get_openai_limiter() -> RateLimiter:
    global _openai_limiter
    if _openai_limiter is None:
        _openai_limiter = RateLimiter(
            name="OpenAI",
            requests_per_second=10.0,
            requests_per_minute=500.0,
            hourly_limit=10000,
            daily_limit=100000,
            initial_backoff=60.0,
            max_backoff=600.0,
        )
    return _openai_limiter


def get_openai_circuit_breaker() -> CircuitBreaker:
    global _openai_circuit_breaker
    if _openai_circuit_breaker is None:
        _openai_circuit_breaker = CircuitBreaker(
            name="OpenAI",
            failure_threshold=5,
            reset_timeout=60.0,
            half_open_max_calls=3,
        )
    return _openai_circuit_breaker


def retry_with_backoff(
    max_retries: int = 3,
    initial_delay: float = 1.0,
    max_delay: float = 60.0,
    exponential_base: float = 2.0,
    retryable_exceptions: tuple = (Exception,),
    circuit_breaker: Optional[CircuitBreaker] = None,
    on_retry=None,
):
    """Decorator: retry with exponential backoff, optional circuit breaker."""
    import functools
    import random

    def decorator(func):
        @functools.wraps(func)
        async def async_wrapper(*args, **kwargs):
            if circuit_breaker and not circuit_breaker.allow_request():
                raise CircuitBreakerOpen(f"Circuit breaker '{circuit_breaker.name}' is open")
            last_exc = None
            for attempt in range(max_retries + 1):
                try:
                    result = await func(*args, **kwargs)
                    if circuit_breaker:
                        circuit_breaker.record_success()
                    return result
                except retryable_exceptions as e:
                    last_exc = e
                    if attempt < max_retries:
                        delay = min(initial_delay * (exponential_base ** attempt), max_delay)
                        delay *= 0.75 + random.random() * 0.5
                        if on_retry:
                            on_retry(attempt + 1, delay, e)
                        else:
                            log.warning(f"Retry {attempt + 1}/{max_retries} after {delay:.1f}s: {type(e).__name__}: {e}")
                        await asyncio.sleep(delay)
                    else:
                        if circuit_breaker:
                            circuit_breaker.record_failure(e)
            raise last_exc

        @functools.wraps(func)
        def sync_wrapper(*args, **kwargs):
            if circuit_breaker and not circuit_breaker.allow_request():
                raise CircuitBreakerOpen(f"Circuit breaker '{circuit_breaker.name}' is open")
            last_exc = None
            for attempt in range(max_retries + 1):
                try:
                    result = func(*args, **kwargs)
                    if circuit_breaker:
                        circuit_breaker.record_success()
                    return result
                except retryable_exceptions as e:
                    last_exc = e
                    if attempt < max_retries:
                        import time as _t, random as _r
                        delay = min(initial_delay * (exponential_base ** attempt), max_delay)
                        delay *= 0.75 + _r.random() * 0.5
                        if on_retry:
                            on_retry(attempt + 1, delay, e)
                        _t.sleep(delay)
                    else:
                        if circuit_breaker:
                            circuit_breaker.record_failure(e)
            raise last_exc

        return async_wrapper if asyncio.iscoroutinefunction(func) else sync_wrapper

    return decorator
