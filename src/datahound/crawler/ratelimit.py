"""Per-host politeness: a minimum interval between requests that adapts to the server.

The limiter uses AIMD (additive-increase / multiplicative-decrease, as in TCP congestion
control): every 429/503 doubles the host's interval, and each success shrinks it by 10%
back toward the configured base. Hosts never see more than one request per interval.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

Sleep = Callable[[float], Awaitable[None]]


@dataclass
class _HostState:
    interval: float
    base: float
    next_slot: float = 0.0
    lock: asyncio.Lock | None = None


class HostRateLimiter:
    def __init__(
        self,
        requests_per_second: float = 1.0,
        max_interval: float = 60.0,
        clock: Callable[[], float] = time.monotonic,
        sleep: Sleep = asyncio.sleep,
    ) -> None:
        if requests_per_second <= 0:
            raise ValueError("requests_per_second must be positive")
        self.base_interval = 1.0 / requests_per_second
        self.max_interval = max_interval
        self._clock = clock
        self._sleep = sleep
        self._hosts: dict[str, _HostState] = {}

    def _state(self, host: str) -> _HostState:
        state = self._hosts.get(host)
        if state is None:
            state = _HostState(self.base_interval, self.base_interval, lock=asyncio.Lock())
            self._hosts[host] = state
        return state

    def set_crawl_delay(self, host: str, delay: float | None) -> None:
        """Robots.txt Crawl-delay raises the floor for a host; it never lowers it."""
        if delay is None or delay <= 0:
            return
        state = self._state(host)
        state.base = max(state.base, delay)
        state.interval = max(state.interval, state.base)

    def interval(self, host: str) -> float:
        return self._state(host).interval

    async def acquire(self, host: str) -> float:
        """Wait for this host's next slot. Returns the seconds waited."""
        state = self._state(host)
        assert state.lock is not None
        async with state.lock:
            now = self._clock()
            wait = max(0.0, state.next_slot - now)
            if wait:
                await self._sleep(wait)
            state.next_slot = max(now, state.next_slot) + state.interval
            return wait

    def penalize(self, host: str, retry_after: float | None = None) -> None:
        state = self._state(host)
        state.interval = min(self.max_interval, state.interval * 2)
        if retry_after:
            state.next_slot = max(state.next_slot, self._clock() + retry_after)

    def reward(self, host: str) -> None:
        state = self._state(host)
        state.interval = max(state.base, state.interval * 0.9)
