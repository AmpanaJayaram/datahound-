"""Collection agents: the API collector, the crawler, and the scout that decides what to fetch."""

from __future__ import annotations

import asyncio
import math
from datetime import UTC, date, datetime, timedelta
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
    version = "8"  # bump when behaviour changes: it invalidates cached results

    async def run(self, ctx: AgentContext, inputs: Inputs) -> AgentOutput:
        product = self.params.get("product", cfpb.PAYMENTS_PRODUCT)
        months = int(self.params.get("months", 24))
        page_size = int(self.params.get("page_size", 1000))
        size = page_size
        max_window = int(self.params.get("max_window", 100_000))
        api = self.params.get("api_url", cfpb.COMPLAINTS_API)
        end = (
            date.fromisoformat(self.params["end"])
            if self.params.get("end")
            else datetime.now(UTC).date().replace(day=1)
        )
        starts = month_starts(end, months)

        async with make_fetcher(ctx) as fetcher:

            async def window(lo: date, hi: date) -> tuple[list[dict[str, Any]], int, int]:
                """All complaints received from ``lo`` to ``hi``, both inclusive.

                The live API ignores the ``frm`` offset (every page comes back the same), so
                the reliable way to get everything is to make windows small enough to fit in
                one page: a window holding more rows than one page is split by days and each
                part fetched on its own. A single day that still overflows (a mass-complaint
                event can bring 14,000 in a day) is paged with ``search_after`` cursors,
                and paging stops as soon as a page brings nothing new.
                """
                nonlocal size
                used = size
                res = await fetcher.get(api, cfpb.complaints_query(product, lo, hi, 0, used))
                if res.status == 400 and used > 100:
                    size = 100  # the server rejected the page size: fall back
                    return await window(lo, hi)
                if not res.ok:
                    ctx.log.warning("window %s..%s failed: %s", lo, hi, res.error)
                    return [], 0, 1
                first = res.json()
                page, total = cfpb.parse_complaints_page(first)
                days = (hi - lo).days + 1
                if total > len(page) and days > 1:
                    parts = min(days, math.ceil(total / (used * 0.8)))
                    edges = [lo + timedelta(days=round(i * days / parts)) for i in range(parts + 1)]
                    results = await asyncio.gather(
                        *(
                            window(edges[i], edges[i + 1] - timedelta(days=1))
                            for i in range(parts)
                            if edges[i + 1] > edges[i]
                        )
                    )
                    return (
                        [r for rows, _, _ in results for r in rows],
                        sum(t for _, t, _ in results),
                        sum(f for _, _, f in results),
                    )
                rows = list(page)
                seen = {r["complaint_id"] for r in rows}
                failures = 0
                payload = first
                while len(rows) < min(total, max_window):  # one day larger than a page
                    query = cfpb.complaints_query(product, lo, hi, len(rows), size)
                    cursor = cfpb.next_cursor(payload)
                    if cursor:
                        query["search_after"] = cursor
                    res = await fetcher.get(api, query)
                    if not res.ok:
                        failures += 1
                        break
                    payload = res.json()
                    fresh = [
                        r
                        for r in cfpb.parse_complaints_page(payload)[0]
                        if r["complaint_id"] not in seen
                    ]
                    if not fresh:
                        ctx.log.warning(
                            "%s: paging stalled (cursor %s); kept %d of %d",
                            lo,
                            cursor,
                            len(rows),
                            total,
                        )
                        break
                    seen.update(r["complaint_id"] for r in fresh)
                    rows.extend(fresh)
                if len(rows) != total:
                    ctx.log.warning("%s..%s: kept %d of %d", lo, hi, len(rows), total)
                return rows, total, failures
                while len(rows) < min(total, max_window):  # one day larger than a page
                    res = await fetcher.get(
                        api, cfpb.complaints_query(product, lo, hi, len(rows), size)
                    )
                    if not res.ok:
                        failures += 1
                        break
                    fresh = [
                        r
                        for r in cfpb.parse_complaints_page(res.json())[0]
                        if r["complaint_id"] not in seen
                    ]
                    if not fresh:
                        ctx.log.warning(
                            "%s: server ignores offsets; kept %d of %d", lo, len(rows), total
                        )
                        break
                    seen.update(r["complaint_id"] for r in fresh)
                    rows.extend(fresh)
                if len(rows) != total:
                    ctx.log.warning("%s..%s: kept %d of %d", lo, hi, len(rows), total)
                return rows, total, failures

            async def one_month(start: date) -> tuple[list[dict[str, Any]], int, int]:
                return await window(start, _next_month(start) - timedelta(days=1))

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
