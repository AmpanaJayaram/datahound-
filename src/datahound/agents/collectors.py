"""Collection agents: the API collector, the crawler, and the scout that decides what to fetch."""

from __future__ import annotations

import asyncio
from datetime import UTC, date, datetime
from typing import Any
from urllib.parse import urlsplit

from ..core import Agent, AgentContext, AgentOutput, Inputs, TaskSpec
from ..crawler import Crawler, FetchPolicy, Frontier, PoliteFetcher
from ..sources import cfpb
from ..text import best_match, company_key, split_respondents


def make_fetcher(ctx: AgentContext, **overrides: Any) -> PoliteFetcher:
    conf = {**ctx.settings.get("fetch", {}), **overrides}
    allowed = FetchPolicy.__dataclass_fields__
    return PoliteFetcher(FetchPolicy(**{k: v for k, v in conf.items() if k in allowed}))


def month_starts(end_exclusive: date, months: int) -> list[date]:
    out = []
    y, m = end_exclusive.year, end_exclusive.month
    for _ in range(months):
        m -= 1
        if m == 0:
            y, m = y - 1, 12
        out.append(date(y, m, 1))
    return sorted(out)


def _next_month(d: date) -> date:
    return date(d.year + (d.month == 12), d.month % 12 + 1, 1)


class CFPBComplaintsCollector(Agent):
    """Pulls complaints from the CFPB API one month at a time.

    Monthly slices keep each query under the search index's 10,000-result paging limit,
    and pagination follows however many rows the API actually returns, so the agent
    works whatever page size the server allows.
    """

    name = "cfpb_complaints"
    version = "2"

    async def run(self, ctx: AgentContext, inputs: Inputs) -> AgentOutput:
        product = self.params.get("product", cfpb.PAYMENTS_PRODUCT)
        months = int(self.params.get("months", 24))
        page_size = int(self.params.get("page_size", 1000))
        size = page_size
        max_window = int(self.params.get("max_window", 10_000))
        api = self.params.get("api_url", cfpb.COMPLAINTS_API)
        end = (
            date.fromisoformat(self.params["end"])
            if self.params.get("end")
            else datetime.now(UTC).date().replace(day=1)
        )
        starts = month_starts(end, months)

        async with make_fetcher(ctx) as fetcher:

            async def window(lo: date, hi: date) -> tuple[list[dict[str, Any]], int, int]:
                """All complaints received in [lo, hi). The search index pages at most
                10,000 results deep, so a window holding more is split in half."""
                nonlocal size
                rows: list[dict[str, Any]] = []
                frm, total, failures = 0, None, 0
                while total is None or frm < min(total, max_window):
                    used = size
                    res = await fetcher.get(api, cfpb.complaints_query(product, lo, hi, frm, used))
                    if res.status == 400 and used > 100:
                        size = 100  # the server rejected the page size: fall back
                        continue
                    if not res.ok:
                        failures += 1
                        ctx.log.warning("window %s..%s page %s failed: %s", lo, hi, frm, res.error)
                        break
                    page, total = cfpb.parse_complaints_page(res.json())
                    if total > max_window and (hi - lo).days > 1 and frm == 0:
                        mid = lo + (hi - lo) // 2
                        (a, ta, fa), (b, tb, fb) = await asyncio.gather(
                            window(lo, mid), window(mid, hi)
                        )
                        return a + b, ta + tb, fa + fb
                    if not page:
                        break
                    rows.extend(page)
                    frm += len(page)
                return rows, total or 0, failures

            async def one_month(start: date) -> tuple[list[dict[str, Any]], int, int]:
                return await window(start, _next_month(start))

            results = await asyncio.gather(*(one_month(s) for s in starts))

        rows = [r for month_rows, _, _ in results for r in month_rows]
        coverage = [
            {"month": s.isoformat()[:7], "fetched": len(r), "available": t, "failed_pages": f}
            for s, (r, t, f) in zip(starts, results, strict=True)
        ]
        return AgentOutput(
            artifacts={"complaints_raw": rows, "collection_coverage": coverage},
            metrics={
                "records": len(rows),
                "months": len(starts),
                "first_month": starts[0].isoformat()[:7],
                "last_month": starts[-1].isoformat()[:7],
                "available": sum(c["available"] for c in coverage),
                "failed_pages": sum(c["failed_pages"] for c in coverage),
                "http": dict(fetcher.stats),
            },
        )


class EnforcementCrawler(Agent):
    """Crawls the paginated enforcement-actions index (listing pages only)."""

    name = "enforcement_crawler"

    async def run(self, ctx: AgentContext, inputs: Inputs) -> AgentOutput:
        start = self.params.get("start_url", cfpb.ENFORCEMENT_INDEX)
        host = urlsplit(start).hostname or ""
        frontier = Frontier(
            allowed_hosts={host},
            allow=[r"/enforcement/actions/(\?page=\d+)?$"],
            max_depth=int(self.params.get("max_pages", 60)),
            max_pages=int(self.params.get("max_pages", 60)),
        )
        async with make_fetcher(ctx) as fetcher:
            result = await Crawler(
                fetcher, frontier, cfpb.parse_enforcement_listing, workers=2
            ).run([start])
        actions = list({r["slug"]: r for r in result.records}.values())
        actions.sort(key=lambda r: r.get("date_filed") or "", reverse=True)
        return AgentOutput(
            artifacts={"enforcement_actions": actions},
            metrics={
                "listing_pages": result.pages_ok,
                "failed_pages": result.pages_failed,
                "actions": len(actions),
                "http": dict(fetcher.stats),
                "failures": result.failures[:10],
            },
        )


class EnforcementScout(Agent):
    """Decides which enforcement actions deserve a detail-page fetch, then spawns the work.

    It reads the validated complaints (another agent's output), finds the most-complained-
    about companies, matches them to enforcement respondents, adds actions whose summary
    is about payments, and fans out one ``enforcement_detail`` task per batch of pages.
    """

    name = "enforcement_scout"
    version = "2"

    async def run(self, ctx: AgentContext, inputs: Inputs) -> AgentOutput:
        top_n = int(self.params.get("top_companies", 50))
        keywords = [
            k.lower()
            for k in self.params.get(
                "keywords",
                [
                    "payment",
                    "remittance",
                    "money transfer",
                    "prepaid",
                    "wallet",
                    "cash app",
                    "zelle",
                    "crypto",
                    "virtual currency",
                    "peer-to-peer",
                    "electronic fund",
                ],
            )
        ]
        batch = int(self.params.get("batch_size", 10))
        cap = int(self.params.get("max_details", 60))

        complaints: list[dict[str, Any]] = inputs.get("complaints")
        counts: dict[str, int] = {}
        names: dict[str, str] = {}
        for c in complaints:
            key = c["company_key"]
            counts[key] = counts.get(key, 0) + 1
            names.setdefault(key, c["company"])
        top = [names[k] for k, _ in sorted(counts.items(), key=lambda kv: -kv[1])[:top_n]]

        decisions = []
        for action in inputs.get("enforcement_actions"):
            matched = None
            for resp in split_respondents(action["title"]):
                matched = best_match(resp, top)
                if matched:
                    break
            text = f"{action['title']} {action.get('summary', '')}".lower()
            hits = [k for k in keywords if k in text]
            reason = (
                "complained-about company"
                if matched
                else (f"payments keyword: {hits[0]}" if hits else "")
            )
            decisions.append(
                {
                    "slug": action["slug"],
                    "url": action["url"],
                    "title": action["title"],
                    "date_filed": action.get("date_filed"),
                    "matched_company": matched,
                    "matched_company_key": company_key(matched) if matched else None,
                    "reason": reason,
                    "selected": False,
                }
            )
        ranked = sorted(
            (d for d in decisions if d["reason"]),
            key=lambda d: (d["matched_company"] is None, d["date_filed"] or ""),
            reverse=False,
        )
        chosen = sorted(ranked[:cap], key=lambda d: d["matched_company"] is None)
        for d in chosen:
            d["selected"] = True
        urls = [d["url"] for d in chosen]
        spawn = [
            TaskSpec(
                id=f"{ctx.task_id}.detail_{i // batch:02d}",
                agent="enforcement_detail",
                params={"urls": urls[i : i + batch]},
                retries=2,
            )
            for i in range(0, len(urls), batch)
        ]
        return AgentOutput(
            artifacts={"scout_decisions": decisions},
            metrics={
                "actions_considered": len(decisions),
                "matched_to_top_companies": sum(1 for d in decisions if d["matched_company"]),
                "selected": len(urls),
                "spawned_tasks": len(spawn),
            },
            spawn=spawn,
        )


class EnforcementDetail(Agent):
    """Fetches and parses one batch of enforcement-action pages."""

    name = "enforcement_detail"

    async def run(self, ctx: AgentContext, inputs: Inputs) -> AgentOutput:
        rows, failed = [], []
        async with make_fetcher(ctx) as fetcher:
            pages = await asyncio.gather(*(fetcher.get(u) for u in self.params["urls"]))
        for page in pages:
            if page.ok:
                rows.append(cfpb.parse_enforcement_detail(page.url, page.text))
            else:
                failed.append({"url": page.url, "error": page.error})
        if pages and not rows:
            raise RuntimeError(f"all {len(pages)} detail pages failed")
        return AgentOutput(
            artifacts={"enforcement_details": rows}, metrics={"parsed": len(rows), "failed": failed}
        )
