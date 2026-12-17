"""Offline benchmarks with measured numbers. Run with ``datahound bench``.

* ``crawler``: a naive async crawler vs DataHound's crawler on a local site that rate
  limits, fails 15% of requests, stalls, and hides robots.txt traps.
* ``spikes``: robust (median/MAD) vs mean/std spike detection on synthetic series with
  known injected spikes, including companies that spiked before.
* ``critic``: how many invented numbers the grounding critic catches in summaries, and
  how many clean summaries it wrongly flags.
* ``orchestrator``: the full pipeline offline, cold vs cached.
"""

from __future__ import annotations

import asyncio
import random
import re
import tempfile
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

import httpx
import numpy as np
import pandas as pd

from ..agents import REGISTRY
from ..core import Orchestrator, Pipeline
from ..crawler import Crawler, FetchPolicy, Frontier, PoliteFetcher
from ..grounding import check_grounding, extract_numbers
from ..sources import cfpb
from .fakesite import API_PATH, FakeCFPB, Faults, synth_actions, synth_complaints

PIPELINE = Path(__file__).resolve().parents[3] / "pipelines" / "payments_radar.yaml"


def offline_pipeline(site_url: str, path: Path | None = None, months: int = 36) -> Pipeline:
    """The production pipeline, pointed at a local fake site with fast fetch settings."""
    pipe = Pipeline.from_yaml(path or PIPELINE)
    pipe.settings = {
        **pipe.settings,
        "fetch": {
            "requests_per_second": 200,
            "concurrency": 8,
            "max_retries": 4,
            "backoff_base": 0.05,
            "timeout": 10,
        },
    }
    for t in pipe.tasks:
        if t.agent == "cfpb_complaints":
            t.params.update(api_url=site_url + API_PATH, months=months, end="2026-12-01")
        if t.agent == "enforcement_crawler":
            t.params.update(start_url=site_url + "/enforcement/actions/")
        if t.agent == "validator":
            t.params.update(min_rows=1000)
        if t.agent == "spike_detector":
            t.params.update(min_company_total=50)
    return pipe


DEFAULT_SPIKES = [
    ("Coinbase, Inc.", "2025-06", 3.5),
    ("Western Union Company", "2026-03", 3.0),
    ("Remitly, Inc.", "2025-11", 4.0),
]


def default_site(faults: Faults | None = None, months: int = 36) -> FakeCFPB:
    return FakeCFPB(
        synth_complaints(months=months, spikes=DEFAULT_SPIKES),
        synth_actions(60),
        faults or Faults(),
    )


# ------------------------------------------------------------------ crawler


def _parse_any(url: str, html: str) -> tuple[list[dict[str, Any]], list[str]]:
    if re.search(r"/enforcement/actions/action-\d+/$", url):
        return [cfpb.parse_enforcement_detail(url, html)], []
    records, pages = cfpb.parse_enforcement_listing(url, html)
    hrefs = re.findall(r'href="([^"]+)"', html)
    return [], pages + [r["url"] for r in records] + hrefs


async def _naive_crawl(start: str, concurrency: int = 16, retries: int = 0) -> dict[str, Any]:
    """What most scraping tutorials do: gather everything, no robots.txt, and at best a
    fixed-delay retry loop."""
    seen, ok, failed, records = {start}, 0, 0, 0
    frontier = [start]
    async with httpx.AsyncClient(timeout=10) as client:
        sem = asyncio.Semaphore(concurrency)

        async def one(url: str) -> tuple[str, httpx.Response | None]:
            async with sem:
                resp = None
                for attempt in range(retries + 1):
                    try:
                        resp = await client.get(url)
                    except httpx.HTTPError:
                        resp = None
                    if resp is not None and resp.status_code == 200:
                        break
                    if attempt < retries:
                        await asyncio.sleep(0.5)
                return url, resp

        while frontier:
            results = await asyncio.gather(*(one(u) for u in frontier))
            frontier = []
            for url, resp in results:
                if resp is None or resp.status_code != 200:
                    failed += 1
                    continue
                ok += 1
                recs, links = _parse_any(url, resp.text)
                records += len(recs)
                for link in links:
                    full = str(httpx.URL(url).join(link))
                    if full.startswith(start.split("/enforcement")[0]) and full not in seen:
                        seen.add(full)
                        frontier.append(full)
    return {"pages_ok": ok, "pages_failed": failed, "detail_records": records}


async def _datahound_crawl(start: str) -> dict[str, Any]:
    host = httpx.URL(start).host
    policy = FetchPolicy(
        requests_per_second=40, concurrency=8, max_retries=6, backoff_base=0.1, timeout=10
    )
    async with PoliteFetcher(policy) as fetcher:
        crawler = Crawler(
            fetcher, Frontier({host}, max_depth=5, max_pages=500), _parse_any, workers=8
        )
        res = await crawler.run([start])
    return {
        "pages_ok": res.pages_ok,
        "pages_failed": res.pages_failed,
        "detail_records": len(res.records),
        "robots_blocked": fetcher.stats["robots_blocked"],
        "retries": fetcher.stats["retries"],
    }


async def bench_crawler(trials: int = 3) -> dict[str, Any]:
    faults: dict[str, Any] = dict(
        error_rate=0.15, rate_limit_rps=60, retry_after=1, slow_rate=0.05, slow_seconds=0.3
    )
    rows = []
    for trial in range(trials):
        crawlers: list[tuple[str, Callable[[str], Awaitable[dict[str, Any]]]]] = [
            ("naive", _naive_crawl),
            ("naive_with_3_retries", lambda u: _naive_crawl(u, retries=3)),
            ("datahound", _datahound_crawl),
        ]
        for name, fn in crawlers:
            with FakeCFPB([], synth_actions(60), Faults(seed=trial, **faults)) as site:
                t0 = time.perf_counter()
                out = await fn(site.url + "/enforcement/actions/")
                out.update(
                    crawler=name,
                    trial=trial,
                    seconds=time.perf_counter() - t0,
                    requests=site.counters["requests"],
                    served_429=site.counters["served_429"],
                    served_503=site.counters["served_503"],
                    robots_violations=site.counters["robots_violations"],
                )
                rows.append(out)
    df = pd.DataFrame(rows)
    summary = {}
    for name, g in df.groupby("crawler"):
        summary[name] = {
            "detail_pages_recovered": f"{g['detail_records'].mean():.1f} / 60",
            "recall": round(float(g["detail_records"].mean() / 60), 3),
            "robots_violations": round(float(g["robots_violations"].mean()), 1),
            "rate_limit_responses_429": round(float(g["served_429"].mean()), 1),
            "requests_sent": round(float(g["requests"].mean()), 1),
            "seconds": round(float(g["seconds"].mean()), 2),
        }
    return {
        "setup": {
            "site": "local fake CFPB enforcement site, 60 detail pages",
            "faults": faults,
            "trials": trials,
        },
        "results": summary,
    }


# ------------------------------------------------------------------ spikes


def _synthetic_counts(
    rng: np.random.Generator, companies: int = 40, months: int = 36, spikes_per_company: float = 0.5
) -> tuple[pd.DataFrame, set[tuple[str, str]]]:
    idx = pd.period_range("2024-01", periods=months, freq="M").astype(str)
    data, truth = {}, set()
    for c in range(companies):
        base = rng.lognormal(mean=4.0, sigma=0.8)  # ~55 complaints a month, heavy tail
        trend = 1 + rng.normal(0.01, 0.01) * np.arange(months)
        season = 1 + 0.1 * np.sin(np.arange(months) / 12 * 2 * np.pi + rng.uniform(0, 6))
        lam = base * trend * season
        # each company gets a random number of spikes after a warm-up year
        n_spikes = rng.poisson(spikes_per_company * 2)
        at = rng.choice(np.arange(8, months), size=min(n_spikes, months - 8), replace=False)
        for m in at:
            lam[m] *= rng.uniform(2.0, 4.0)
            truth.add((f"c{c}", idx[m]))
        data[f"c{c}"] = rng.poisson(lam)
    return pd.DataFrame(data, index=idx), truth


def _prf(found: set[tuple[str, str]], truth: set[tuple[str, str]]) -> dict[str, float]:
    tp = len(found & truth)
    p = tp / len(found) if found else 0.0
    r = tp / len(truth) if truth else 0.0
    return {"precision": p, "recall": r, "f1": 2 * p * r / (p + r) if p + r else 0.0}


async def bench_spikes(trials: int = 50, seed: int = 11) -> dict[str, Any]:
    from ..agents.analysis import detect_spikes, detect_spikes_meanstd

    rng = np.random.default_rng(seed)
    scores: dict[str, list[dict[str, float]]] = {"robust_median_mad": [], "mean_std": []}
    n_truth = 0
    for _ in range(trials):
        counts, truth = _synthetic_counts(rng)
        n_truth += len(truth)
        robust = {(s["entity"], s["month"]) for s in detect_spikes(counts, min_count=10)}
        naive = {(s["entity"], s["month"]) for s in detect_spikes_meanstd(counts, min_count=10)}
        scores["robust_median_mad"].append(_prf(robust, truth))
        scores["mean_std"].append(_prf(naive, truth))
    out = {
        k: {m: round(float(np.mean([s[m] for s in v])), 3) for m in ("precision", "recall", "f1")}
        for k, v in scores.items()
    }
    return {
        "setup": {
            "trials": trials,
            "companies_per_trial": 40,
            "months": 36,
            "injected_spikes_total": n_truth,
            "spike_size": "2x to 4x the expected month",
        },
        "results": out,
    }


# ------------------------------------------------------------------ critic


def _perturb(text: str, rng: random.Random) -> list[str]:
    """One variant per number: that number replaced by a plausible wrong value."""
    variants = []
    for m in extract_numbers(text):
        token = re.escape(m.text.split()[0].lstrip("$")) if m.text else None
        if not token:
            continue
        num = re.search(r"\d[\d,]*(?:\.\d+)?", m.text)
        if not num:
            continue
        raw = num.group(0)
        digits = raw.replace(",", "")
        decimals = len(digits.split(".")[1]) if "." in digits else 0
        value = float(digits) * rng.choice([0.6, 0.75, 1.3, 1.5, 2.0])
        if abs(value - float(digits)) < 10**-decimals:
            value = float(digits) + 10**-decimals * 3
        new = f"{value:,.{decimals}f}" if "," in raw else f"{value:.{decimals}f}"
        i = text.find(m.text)
        if i < 0:
            continue
        variants.append(text[:i] + m.text.replace(raw, new, 1) + text[i + len(m.text) :])
    return variants


async def bench_critic(seeds: tuple[int, ...] = (1, 2, 3)) -> dict[str, Any]:
    from ..agents.reporting import template_summary

    rng = random.Random(0)
    clean_flagged = clean_total = caught = injected = 0
    with tempfile.TemporaryDirectory() as tmp:
        for seed in seeds:
            site = FakeCFPB(
                synth_complaints(months=30, seed=seed, spikes=DEFAULT_SPIKES),
                synth_actions(40, seed=seed),
            )
            with site:
                orch = Orchestrator(
                    REGISTRY, runs_dir=Path(tmp) / "runs", cache_dir=None, max_parallel=4
                )
                manifest = await orch.run(offline_pipeline(site.url, months=30))
            if manifest["status"] != "succeeded":
                raise RuntimeError(f"pipeline failed: {manifest['counts']}")
            facts = orch.artifact("report", "facts")
            brief = orch.artifact("report", "brief")
            summary = template_summary(facts)
            for text in (summary, brief):
                clean_total += 1
                clean_flagged += bool(check_grounding(text, facts).ungrounded)
            original = [m.value for m in extract_numbers(summary)]
            for variant in _perturb(summary, rng):
                if [m.value for m in extract_numbers(variant)] == original:
                    continue  # the edit did not change a checked number
                injected += 1
                caught += bool(check_grounding(variant, facts).ungrounded)
    return {
        "setup": {
            "fact_sets": len(seeds),
            "method": "replace one number in a correct "
            "summary with a wrong one (x0.6 to x2.0), one variant per number",
        },
        "results": {
            "note": "misses are wrong figures that equal some other true figure",
            "invented_numbers": injected,
            "caught": caught,
            "detection_rate": round(caught / injected, 3) if injected else None,
            "clean_texts": clean_total,
            "false_alarms": clean_flagged,
        },
    }


# ------------------------------------------------------------------ orchestrator


async def bench_orchestrator() -> dict[str, Any]:
    with tempfile.TemporaryDirectory() as tmp, default_site() as site:
        timings = {}
        for label in ("cold", "warm_cache"):
            orch = Orchestrator(
                REGISTRY, runs_dir=Path(tmp) / "runs", cache_dir=Path(tmp) / "cache", max_parallel=4
            )
            t0 = time.perf_counter()
            m = await orch.run(offline_pipeline(site.url))
            timings[label] = {
                "seconds": round(time.perf_counter() - t0, 2),
                "status": m["status"],
                "tasks": m["counts"],
                "http_requests_to_site": site.counters["requests"],
            }
            site.counters.clear()
    return {
        "setup": "full payments_radar pipeline against the local fake site, "
        "36 months of synthetic complaints",
        "results": timings,
    }


BENCHES: dict[str, Callable[[], Awaitable[dict[str, Any]]]] = {
    "crawler": bench_crawler,
    "spikes": bench_spikes,
    "critic": bench_critic,
    "orchestrator": bench_orchestrator,
}


async def run(which: str = "all") -> dict[str, Any]:
    names = list(BENCHES) if which == "all" else [which]
    return {name: await BENCHES[name]() for name in names}
