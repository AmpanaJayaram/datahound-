"""A local stand-in for the CFPB site with synthetic data and fault injection.

It serves the same shapes the real site does (the complaints search API and the
enforcement-action pages), so the whole pipeline can run offline in tests and CI, and it
can misbehave on purpose: rate limiting with ``Retry-After``, random 503s, slow responses
and a robots.txt with a trap directory. The server counts what the client did, so a
benchmark can measure politeness as well as success.
"""

from __future__ import annotations

import html
import json
import random
import threading
import time
from collections import Counter
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, urlsplit

from ..sources.cfpb import PAYMENTS_PRODUCT

API_PATH = "/data-research/consumer-complaints/search/api/v1/"
ROBOTS = "User-agent: *\nDisallow: /private/\nDisallow: /*?print=*\n"

COMPANIES = [
    "Block, Inc.",
    "PayPal Holdings, Inc.",
    "Coinbase, Inc.",
    "Western Union Company",
    "MoneyGram International, Inc.",
    "Early Warning Services, LLC",
    "Wise US Inc.",
    "Remitly, Inc.",
    "Green Dot Corporation",
    "Paysafe Group",
    "Payoneer Inc.",
    "Chime Financial, Inc",
    "Netspend Corporation",
    "Robinhood Markets, Inc.",
    "Euronet Worldwide, Inc.",
    "Intermex Wire Transfer, LLC",
]
ISSUES = {
    "Fraud or scam": 0.04,
    "Managing, opening, or closing your mobile wallet account": 0.10,
    "Problem with a lender or other company charging your account": 0.18,
    "Other transaction problem": 0.12,
    "Money was not available when promised": 0.20,
    "Wrong amount charged or received": 0.30,
    "Unauthorized transactions or other transaction problem": 0.08,
    "Confusing or misleading advertising or marketing": 0.05,
}
STATES = ["CA", "TX", "FL", "NY", "GA", "IL", "PA", "NJ", "NC", "OH", "WA", "AZ", "MD", "VA"]
CHANNELS = ["Web", "Referral", "Phone", "Postal mail"]


def synth_complaints(
    months: int = 36,
    end: date = date(2026, 12, 1),
    seed: int = 7,
    spikes: list[tuple[str, str, float]] | None = None,
    base_per_month: int = 900,
) -> list[dict[str, Any]]:
    """Synthetic complaints with a realistic shape and known, injected spikes.

    ``spikes`` is a list of (company, "YYYY-MM", multiplier). Relief depends on the
    issue, the company and the channel, so a model has real signal to find.
    """
    rng = random.Random(seed)
    spikes = spikes or []
    weights = [1 / (i + 1) ** 0.9 for i in range(len(COMPANIES))]
    company_relief = {c: rng.uniform(0.5, 1.6) for c in COMPANIES}
    issues = list(ISSUES)
    rows: list[dict[str, Any]] = []
    y, m = end.year, end.month
    for _ in range(months):
        y, m = (y - 1, 12) if m == 1 else (y, m - 1)
    first = date(y, m, 1)
    cid = 1_000_000
    month = first
    for _ in range(months):
        nxt = date(month.year + (month.month == 12), month.month % 12 + 1, 1)
        key = month.isoformat()[:7]
        growth = 1 + 0.01 * ((month.year - first.year) * 12 + month.month - first.month)
        for ci, company in enumerate(COMPANIES):
            lam = base_per_month * weights[ci] / sum(weights) * growth
            lam *= rng.uniform(0.85, 1.15)
            for comp, spike_month, mult in spikes:
                if comp == company and spike_month == key:
                    lam *= mult
            n = max(0, int(rng.gauss(lam, lam**0.5)))
            in_spike = any(c == company and m == key for c, m, _ in spikes)
            for _ in range(n):
                issue = (
                    issues[rng.randrange(len(issues))]
                    if rng.random() > 0.3
                    else ("Fraud or scam" if rng.random() < 0.5 else issues[0])
                )
                if in_spike:
                    issue = "Fraud or scam" if rng.random() < 0.6 else issue
                channel = rng.choices(CHANNELS, [0.8, 0.1, 0.07, 0.03])[0]
                p = (
                    ISSUES[issue]
                    * company_relief[company]
                    * (1.4 if channel == "Referral" else 1.0)
                )
                if in_spike:
                    p *= 0.6
                cid += 1
                day = month + timedelta(days=rng.randrange((nxt - month).days))
                in_progress = nxt >= end and rng.random() < 0.3
                rows.append(
                    {
                        "complaint_id": str(cid),
                        "date_received": day.isoformat() + "T12:00:00-05:00",
                        "product": PAYMENTS_PRODUCT,
                        "sub_product": rng.choice(
                            [
                                "Mobile or digital wallet",
                                "Domestic (US) money transfer",
                                "International money transfer",
                                "Virtual currency",
                            ]
                        ),
                        "issue": issue,
                        "sub_issue": None if rng.random() < 0.3 else f"{issue[:20]}: detail",
                        "company": company,
                        "state": rng.choice(STATES),
                        "zip_code": None,
                        "company_response": "In progress"
                        if in_progress
                        else (
                            "Closed with monetary relief"
                            if rng.random() < min(p, 0.95)
                            else "Closed with explanation"
                        ),
                        "company_public_response": None,
                        "timely": "Yes" if rng.random() < 0.97 else "No",
                        "submitted_via": channel,
                        "tags": "Older American" if rng.random() < 0.08 else None,
                    }
                )
        month = nxt
    rng.shuffle(rows)
    return rows


def synth_actions(n: int = 60, seed: int = 3) -> list[dict[str, Any]]:
    rng = random.Random(seed)
    out = []
    for i in range(n):
        company = COMPANIES[i % len(COMPANIES)] if i % 3 == 0 else f"Lender {i} LLC"
        penalty = rng.choice([1, 2.5, 5, 10, 55]) * 1e6
        d = date(2026, 11, 1) - timedelta(days=30 * i)
        slug = f"action-{i:03d}"
        out.append(
            {
                "slug": slug,
                "title": company,
                "date": d,
                "summary": f"The CFPB took action against {company} over payment practices. "
                f"The order requires a ${penalty / 1e6:g} million civil money penalty "
                f"and ${penalty / 2e6:g} million in consumer redress.",
            }
        )
    return out


@dataclass
class Faults:
    error_rate: float = 0.0  # share of requests answered 503
    rate_limit_rps: float | None = None  # answer 429 when clients go faster than this
    retry_after: int = 1
    slow_rate: float = 0.0
    slow_seconds: float = 0.0
    seed: int = 0


@dataclass
class FakeCFPB:
    complaints: list[dict[str, Any]] = field(default_factory=list)
    actions: list[dict[str, Any]] = field(default_factory=list)
    faults: Faults = field(default_factory=Faults)
    robots_txt: str = ROBOTS
    max_page_size: int = 10_000
    honor_offsets: bool = False  # the live API ignores ``frm``; so does this fake by default
    supports_search_after: bool = True  # deep pages via ``search_after``, as the live API
    max_result_window: int = 10_000  # the search index serves no row past this depth
    counters: Counter[str] = field(default_factory=Counter)

    def __post_init__(self) -> None:
        self._rng = random.Random(self.faults.seed)
        self._lock = threading.Lock()
        self._last = 0.0
        self._server: ThreadingHTTPServer | None = None
        self._by_date = sorted(self.complaints, key=lambda r: r["date_received"], reverse=True)

    # ---------------------------------------------------------------- lifecycle
    def __enter__(self) -> FakeCFPB:
        site = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802
                status, headers, body = site.handle(self.path)
                self.send_response(status)
                for k, v in headers.items():
                    self.send_header(k, v)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args: Any) -> None:
                pass

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._server.daemon_threads = True
        threading.Thread(target=self._server.serve_forever, daemon=True).start()
        return self

    def __exit__(self, *exc: object) -> None:
        if self._server:
            self._server.shutdown()
            self._server.server_close()

    @property
    def url(self) -> str:
        assert self._server is not None
        return f"http://127.0.0.1:{self._server.server_address[1]}"

    # ---------------------------------------------------------------- routing
    def handle(self, raw_path: str) -> tuple[int, dict[str, str], bytes]:
        parts = urlsplit(raw_path)
        path, query = parts.path, parse_qs(parts.query)
        self.counters["requests"] += 1
        if path == "/robots.txt":
            self.counters["robots_txt"] += 1
            return 200, {"Content-Type": "text/plain"}, self.robots_txt.encode()
        if path.startswith("/private/") or "print" in query:
            self.counters["robots_violations"] += 1
        with self._lock:
            now = time.monotonic()
            too_fast = (
                self.faults.rate_limit_rps is not None
                and now - self._last < 1 / self.faults.rate_limit_rps
            )
            if not too_fast:
                self._last = now
            roll = self._rng.random()
            slow = self._rng.random() < self.faults.slow_rate
        if too_fast:
            self.counters["served_429"] += 1
            return 429, {"Retry-After": str(self.faults.retry_after)}, b"slow down"
        if roll < self.faults.error_rate:
            self.counters["served_503"] += 1
            return 503, {}, b"unavailable"
        if slow:
            time.sleep(self.faults.slow_seconds)
        if path == API_PATH:
            return self._api(query)
        if path == "/enforcement/actions/":
            page = int(query.get("page", ["1"])[0])
            return (
                200,
                {"Content-Type": "text/html", "ETag": f'"list-{page}"'},
                self._listing(page).encode(),
            )
        if path.startswith("/enforcement/actions/"):
            slug = path.strip("/").rsplit("/", 1)[-1]
            action = next((a for a in self.actions if a["slug"] == slug), None)
            if action:
                return 200, {"Content-Type": "text/html"}, self._detail(action).encode()
        if path.startswith("/private/"):
            return 200, {"Content-Type": "text/html"}, b"<html>trap</html>"
        return 404, {}, b"not found"

    @staticmethod
    def _sort_key(r: dict[str, Any]) -> tuple[int, int]:
        when = datetime.fromisoformat(r["date_received"])
        return int(when.timestamp() * 1000), int(r["complaint_id"])

    def _api(self, q: dict[str, list[str]]) -> tuple[int, dict[str, str], bytes]:
        size = int(q.get("size", ["25"])[0])
        if size > self.max_page_size:
            return 400, {}, b'{"error": "size too large"}'
        asked = int(q.get("frm", ["0"])[0])
        if asked + size > self.max_result_window:
            return 400, {}, b'{"error": "Result window is too large"}'
        frm = asked if self.honor_offsets else 0
        lo, hi = q.get("date_received_min", [""])[0], q.get("date_received_max", ["9999"])[0]
        desc = q.get("sort", ["created_date_desc"])[0] != "created_date_asc"
        rows = sorted(
            (r for r in self._by_date if lo <= r["date_received"][:10] <= hi),
            key=self._sort_key,
            reverse=desc,
        )
        matched = len(rows)
        after = q.get("search_after", [""])[0]
        if after and self.supports_search_after:
            ms, cid = (int(x) for x in after.split("_"))
            rows = [r for r in rows if (self._sort_key(r) < (ms, cid)) == desc]
            frm = 0
        hits = [{"_source": r, "sort": list(self._sort_key(r))} for r in rows[frm : frm + size]]
        body = {
            "hits": {"total": {"value": matched, "relation": "eq"}, "hits": hits},
            "_meta": {"license": "CC0"},
        }
        self.counters["api_pages"] += 1
        return 200, {"Content-Type": "application/json"}, json.dumps(body).encode()

    def _listing(self, page: int, per_page: int = 25) -> str:
        pages = max(1, -(-len(self.actions) // per_page))
        chunk = self.actions[(page - 1) * per_page : page * per_page]
        arts = "".join(
            f"<article><p>Date filed: <time>{a['date'].strftime('%b %d, %Y').upper()}</time>"
            f'</p><h3><a href="/enforcement/actions/{a["slug"]}/">{html.escape(a["title"])}'
            f"</a></h3><div>{html.escape(a['summary'])}</div></article>"
            for a in chunk
        )
        nxt = f'<a href="/enforcement/actions/?page={page + 1}">Next</a>' if page < pages else ""
        trap = '<a href="/private/admin">admin</a><a href="?print=1">print</a>'
        return f"<html><body><main>{arts}<nav>{nxt}{trap}</nav></main></body></html>"

    def _detail(self, a: dict[str, Any]) -> str:
        return (
            f"<html><body><main><h1>{html.escape(a['title'])}</h1>"
            f"<p>{html.escape(a['summary'])} This text pads the paragraph past the length "
            f"used to find the summary body.</p>"
            f"<div><h3>Forum</h3>Administrative</div>"
            f"<div><h3>Docket number</h3>2026-CFPB-{a['slug'][-3:]}</div>"
            f"<div><h3>Initial filing date</h3>{a['date'].strftime('%b %d, %Y').upper()}</div>"
            f"<div><h3>Status</h3>Active</div>"
            f"<div><h3>Products</h3><ul><li>Payments</li></ul></div>"
            f"</main></body></html>"
        )
