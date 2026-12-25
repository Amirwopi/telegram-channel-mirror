"""Async rolling-window and per-message cooldown rate limiter with live reconfiguration."""

from __future__ import annotations

import asyncio
import time
from collections import deque
from dataclasses import dataclass


@dataclass(frozen=True)
class RateLimitSnapshot:
    cooldown_seconds: float
    max_per_minute: int
    sent_last_minute: int
    next_available_in: float


class RateLimiter:
    """Enforces both a per-message cooldown and a rolling 60-second ceiling."""

    def __init__(self, cooldown_seconds: float, max_per_minute: int) -> None:
        self._cooldown = max(0.0, float(cooldown_seconds))
        self._max_per_minute = max(1, int(max_per_minute))
        self._sent_at: deque[float] = deque()
        self._last_sent: float = 0.0
        self._lock = asyncio.Lock()

    def update(self, cooldown_seconds: float, max_per_minute: int) -> None:
        """Update rate limit parameters at runtime without restarting."""
        self._cooldown = max(0.0, float(cooldown_seconds))
        self._max_per_minute = max(1, int(max_per_minute))

    def snapshot(self) -> RateLimitSnapshot:
        """Return non-blocking diagnostic telemetry about current rate window."""
        now = time.monotonic()
        while self._sent_at and now - self._sent_at[0] >= 60.0:
            self._sent_at.popleft()

        cooldown_wait = (
            max(0.0, self._cooldown - (now - self._last_sent))
            if self._last_sent > 0
            else 0.0
        )
        rate_wait = 0.0
        if self._max_per_minute > 0 and len(self._sent_at) >= self._max_per_minute:
            rate_wait = max(0.0, 60.0 - (now - self._sent_at[0]))

        return RateLimitSnapshot(
            cooldown_seconds=self._cooldown,
            max_per_minute=self._max_per_minute,
            sent_last_minute=len(self._sent_at),
            next_available_in=round(max(cooldown_wait, rate_wait), 2),
        )

    async def acquire(self) -> None:
        """Wait until sending the next message satisfies both local limits."""
        async with self._lock:
            while True:
                now = time.monotonic()
                while self._sent_at and now - self._sent_at[0] >= 60.0:
                    self._sent_at.popleft()

                cooldown_wait = (
                    max(0.0, self._cooldown - (now - self._last_sent))
                    if self._last_sent > 0
                    else 0.0
                )
                rate_wait = 0.0
                if self._max_per_minute > 0 and len(self._sent_at) >= self._max_per_minute:
                    rate_wait = max(0.0, 60.0 - (now - self._sent_at[0]))

                delay = max(cooldown_wait, rate_wait)
                if delay <= 0:
                    reserved_at = time.monotonic()
                    self._last_sent = reserved_at
                    self._sent_at.append(reserved_at)
                    return

                # Sleep in short slices if delay is long so live config reductions take effect promptly
                await asyncio.sleep(min(delay, 1.0))
