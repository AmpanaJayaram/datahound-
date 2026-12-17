"""PoliteFetcher: an async HTTP client that behaves like a good citizen and survives bad networks.

What it does for every request:

1. Checks robots.txt (RFC 9309, cached per origin) and refuses disallowed URLs.
2. Waits for the host's rate-limit slot (robots Crawl-delay respected, AIMD on 429/503).
3. Serves fresh responses from a disk cache, and revalidates stale ones with
   ``If-None-Match`` / ``If-Modified-Since`` so unchanged pages cost a 304.
4. Retries timeouts, connection errors and 429/5xx with exponential backoff and full
   jitter, honouring ``Retry-After`` (seconds or HTTP date). Other 4xx are not retried.
5. Streams bodies and aborts anything larger than ``max_bytes``.

Every outcome is counted in ``stats`` so a run can report exactly what happened.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import random
import time
from collections import Counter
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlencode, urlsplit

import httpx

from .ratelimit import HostRateLimiter
from .robots import RobotsPolicy

DEFAULT_USER_AGENT = (
    "DataHound/0.1 (+https://github.com/AmpanaJayaram/datahound-; open-source research crawler)"
)
RETRY_STATUSES = frozenset({429, 500, 502, 503, 504})


@dataclass
class FetchPolicy:
    user_agent: str = DEFAULT_USER_AGENT
    requests_per_second: float = 1.0  # per host
    concurrency: int = 8  # across all hosts
    max_retries: int = 4
    backoff_base: float = 0.5
    backoff_cap: float = 30.0
    retry_after_cap: float = 120.0
    timeout: float = 30.0
    max_bytes: int = 10 * 1024 * 1024
    respect_robots: bool = True
    cache_dir: str | None = None
    cache_max_age: float = 0.0  # seconds a cached response is served without revalidation


@dataclass
class FetchResult:
    url: str
    status: int
    content: bytes = b""
    headers: Mapping[str, str] = field(default_factory=dict)
    attempts: int = 0
    elapsed: float = 0.0
    from_cache: bool = False
    error: str | None = None

    @property
    def ok(self) -> bool:
        return 200 <= self.status < 300 and self.error is None

    @property
    def text(self) -> str:
        return self.content.decode("utf-8", errors="replace")

    def json(self) -> Any:
        return json.loads(self.content)


class _DiskCache:
    def __init__(self, root: str) -> None:
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)

    def _paths(self, url: str) -> tuple[Path, Path]:
        key = hashlib.sha256(url.encode()).hexdigest()
        return self.root / f"{key}.body", self.root / f"{key}.json"

    def get(self, url: str) -> tuple[bytes, dict[str, Any]] | None:
        body, meta = self._paths(url)
        if not (body.exists() and meta.exists()):
            return None
        return body.read_bytes(), json.loads(meta.read_text())

    def put(self, url: str, content: bytes, headers: Mapping[str, str]) -> None:
        body, meta = self._paths(url)
        keep = {
            k: v
            for k, v in headers.items()
            if k.lower() in ("etag", "last-modified", "content-type")
        }
        body.write_bytes(content)
        meta.write_text(json.dumps({"url": url, "stored_at": time.time(), "headers": keep}))


def parse_retry_after(value: str | None, now: float | None = None) -> float | None:
    if not value:
        return None
    value = value.strip()
    if value.isdigit():
        return float(value)
    try:
        when = parsedate_to_datetime(value).timestamp()
    except (TypeError, ValueError):
        return None
    return max(0.0, when - (now if now is not None else time.time()))


class PoliteFetcher:
    def __init__(
        self,
        policy: FetchPolicy | None = None,
        client: httpx.AsyncClient | None = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        rng: random.Random | None = None,
    ) -> None:
        self.policy = policy or FetchPolicy()
        self._client = client
        self._owns_client = client is None
        self._sleep = sleep
        self._rng = rng or random.Random()
        self.limiter = HostRateLimiter(self.policy.requests_per_second, sleep=sleep)
        self._sem = asyncio.Semaphore(self.policy.concurrency)
        self._robots: dict[str, RobotsPolicy] = {}
        self._robots_locks: dict[str, asyncio.Lock] = {}
        self._cache = _DiskCache(self.policy.cache_dir) if self.policy.cache_dir else None
        self.stats: Counter[str] = Counter()

    async def __aenter__(self) -> PoliteFetcher:
        if self._client is None:
            self._client = httpx.AsyncClient(
                timeout=self.policy.timeout,
                follow_redirects=True,
                headers={"User-Agent": self.policy.user_agent},
            )
        return self

    async def __aexit__(self, *exc: object) -> None:
        if self._owns_client and self._client is not None:
            await self._client.aclose()
            self._client = None

    # ------------------------------------------------------------------ robots
    async def robots_for(self, url: str) -> RobotsPolicy:
        parts = urlsplit(url)
        origin = f"{parts.scheme}://{parts.netloc}"
        if origin in self._robots:
            return self._robots[origin]
        lock = self._robots_locks.setdefault(origin, asyncio.Lock())
        async with lock:
            if origin not in self._robots:
                res = await self._request(f"{origin}/robots.txt", check_robots=False)
                if res.error and res.status == 0:
                    policy = RobotsPolicy.disallow_all()  # unreachable
                else:
                    policy = RobotsPolicy.from_status(res.status, res.text)
                self._robots[origin] = policy
                self.limiter.set_crawl_delay(
                    parts.netloc, policy.crawl_delay(self.policy.user_agent)
                )
                self.stats[f"robots_{policy.mode}"] += 1
        return self._robots[origin]

    # ------------------------------------------------------------------ public
    async def get(self, url: str, params: Mapping[str, Any] | None = None) -> FetchResult:
        if params:
            url = f"{url}{'&' if '?' in url else '?'}{urlencode(params, doseq=True)}"
        return await self._request(url, check_robots=self.policy.respect_robots)

    # ----------------------------------------------------------------- private
    def _backoff(self, attempt: int, retry_after: float | None) -> float:
        delay = self._rng.uniform(
            0, min(self.policy.backoff_cap, self.policy.backoff_base * 2**attempt)
        )
        if retry_after is not None:
            delay = max(delay, min(retry_after, self.policy.retry_after_cap))
        return delay

    async def _request(self, url: str, check_robots: bool) -> FetchResult:
        assert self._client is not None, "use 'async with PoliteFetcher()'"
        host = urlsplit(url).netloc
        started = time.monotonic()

        if check_robots and not (await self.robots_for(url)).can_fetch(url, self.policy.user_agent):
            self.stats["robots_blocked"] += 1
            return FetchResult(url, 0, error="robots_disallowed")

        cached = self._cache.get(url) if self._cache else None
        headers: dict[str, str] = {}
        if cached:
            body, meta = cached
            age = time.time() - meta["stored_at"]
            if age <= self.policy.cache_max_age:
                self.stats["cache_fresh_hits"] += 1
                return FetchResult(url, 200, body, meta["headers"], 0, 0.0, from_cache=True)
            if etag := meta["headers"].get("etag") or meta["headers"].get("ETag"):
                headers["If-None-Match"] = etag
            if lm := meta["headers"].get("last-modified") or meta["headers"].get("Last-Modified"):
                headers["If-Modified-Since"] = lm

        last_error = "unknown"
        last_status = 0
        for attempt in range(self.policy.max_retries + 1):
            retry_after: float | None = None
            async with self._sem:
                await self.limiter.acquire(host)
                self.stats["requests"] += 1
                try:
                    async with self._client.stream("GET", url, headers=headers) as resp:
                        last_status = resp.status_code
                        if resp.status_code == 304 and cached:
                            self.stats["cache_revalidated"] += 1
                            self.limiter.reward(host)
                            return FetchResult(
                                url,
                                200,
                                cached[0],
                                cached[1]["headers"],
                                attempt + 1,
                                time.monotonic() - started,
                                True,
                            )
                        if resp.status_code in RETRY_STATUSES:
                            retry_after = parse_retry_after(resp.headers.get("Retry-After"))
                            last_error = f"http_{resp.status_code}"
                            self.stats[f"status_{resp.status_code}"] += 1
                            if resp.status_code in (429, 503):
                                self.limiter.penalize(host, retry_after)
                        else:
                            chunks: list[bytes] = []
                            size = 0
                            async for chunk in resp.aiter_bytes():
                                size += len(chunk)
                                if size > self.policy.max_bytes:
                                    self.stats["too_large"] += 1
                                    return FetchResult(
                                        url,
                                        resp.status_code,
                                        b"",
                                        dict(resp.headers),
                                        attempt + 1,
                                        time.monotonic() - started,
                                        error="too_large",
                                    )
                                chunks.append(chunk)
                            content = b"".join(chunks)
                            result = FetchResult(
                                url,
                                resp.status_code,
                                content,
                                dict(resp.headers),
                                attempt + 1,
                                time.monotonic() - started,
                            )
                            if 200 <= resp.status_code < 300:
                                self.limiter.reward(host)
                                self.stats["ok"] += 1
                                if self._cache:
                                    self._cache.put(url, content, resp.headers)
                            else:
                                self.stats[f"status_{resp.status_code}"] += 1
                                result.error = f"http_{resp.status_code}"
                            return result
                except (httpx.TimeoutException, httpx.TransportError) as exc:
                    last_error = type(exc).__name__
                    last_status = 0
                    self.stats["network_errors"] += 1
            if attempt < self.policy.max_retries:
                self.stats["retries"] += 1
                await self._sleep(self._backoff(attempt, retry_after))

        self.stats["gave_up"] += 1
        return FetchResult(
            url,
            last_status,
            attempts=self.policy.max_retries + 1,
            elapsed=time.monotonic() - started,
            error=last_error,
        )
