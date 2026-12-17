"""Concurrent crawler built on PoliteFetcher and Frontier."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from .fetcher import FetchResult, PoliteFetcher
from .frontier import Frontier

# parse(url, html) -> (records, links to follow)
ParseFn = Callable[[str, str], tuple[list[dict[str, Any]], list[str]]]


@dataclass
class CrawlResult:
    records: list[dict[str, Any]] = field(default_factory=list)
    pages_ok: int = 0
    pages_failed: int = 0
    failures: list[dict[str, Any]] = field(default_factory=list)

    @property
    def success_rate(self) -> float:
        total = self.pages_ok + self.pages_failed
        return self.pages_ok / total if total else 0.0


class Crawler:
    def __init__(
        self, fetcher: PoliteFetcher, frontier: Frontier, parse: ParseFn, workers: int = 4
    ) -> None:
        self.fetcher = fetcher
        self.frontier = frontier
        self.parse = parse
        self.workers = workers

    async def run(self, seeds: list[str]) -> CrawlResult:
        result = CrawlResult()
        for seed in seeds:
            self.frontier.add(seed, 0)
        queue: asyncio.Queue[tuple[str, int]] = asyncio.Queue()
        while (item := self.frontier.pop()) is not None:
            queue.put_nowait(item)

        async def worker() -> None:
            while True:
                url, depth = await queue.get()
                try:
                    page: FetchResult = await self.fetcher.get(url)
                    if not page.ok:
                        result.pages_failed += 1
                        result.failures.append(
                            {"url": url, "status": page.status, "error": page.error}
                        )
                        continue
                    result.pages_ok += 1
                    try:
                        records, links = self.parse(url, page.text)
                    except Exception as exc:  # a broken page must not stop the crawl
                        result.failures.append(
                            {"url": url, "status": page.status, "error": f"parse_error: {exc}"}
                        )
                        continue
                    result.records.extend(records)
                    for link in self.frontier.extend(links, depth + 1, base=url):
                        queue.put_nowait((link, depth + 1))
                finally:
                    queue.task_done()

        tasks = [asyncio.create_task(worker()) for _ in range(self.workers)]
        await queue.join()
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        return result
