"""Consumer Financial Protection Bureau sources.

* Consumer Complaint Database search API (public domain, CC0):
  https://www.consumerfinance.gov/data-research/consumer-complaints/
* Enforcement actions pages: https://www.consumerfinance.gov/enforcement/actions/
  (allowed by the site's robots.txt; crawled politely, about one page per second)
"""

from __future__ import annotations

import re
from datetime import date, datetime
from typing import Any
from urllib.parse import urljoin, urlsplit

from bs4 import BeautifulSoup, Tag

SITE = "https://www.consumerfinance.gov"
COMPLAINTS_API = f"{SITE}/data-research/consumer-complaints/search/api/v1/"
ENFORCEMENT_INDEX = f"{SITE}/enforcement/actions/"
PAYMENTS_PRODUCT = "Money transfer, virtual currency, or money service"

COMPLAINT_FIELDS = (
    "complaint_id",
    "date_received",
    "product",
    "sub_product",
    "issue",
    "sub_issue",
    "company",
    "state",
    "zip_code",
    "company_response",
    "company_public_response",
    "timely",
    "submitted_via",
    "tags",
)


def complaints_query(product: str, start: date, end: date, frm: int, size: int) -> dict[str, Any]:
    return {
        "product": product,
        "date_received_min": start.isoformat(),
        "date_received_max": end.isoformat(),  # inclusive in the live API
        "frm": frm,
        "size": size,
        "no_aggs": "true",
        "sort": "created_date_desc",
    }


def break_point(payload: dict[str, Any], page: int) -> list[Any] | None:
    """The API's own ``search_after`` values for result page ``page`` (1-based)."""
    points = (payload.get("_meta") or {}).get("break_points") or {}
    values = points.get(str(page))
    return list(values) if values else None


def cursor_after(template: list[Any], template_row: dict[str, Any], row: dict[str, Any]) -> str:
    """A ``search_after`` cursor that resumes after ``row``.

    The live API lists cursors for the first pages only (``_meta.break_points``), and it
    ignores ``frm`` on its own, so deeper pages need cursors built here. ``template`` is a
    cursor the API gave, pointing just after ``template_row``; every value in it that
    equals that row's complaint id is swapped for ``row``'s, and the rest (the sort date,
    the same for every row of a one-day window) is kept.
    """
    old = str(template_row.get("complaint_id"))
    new = str(row.get("complaint_id"))
    return "_".join(new if str(v) == old else str(v) for v in template)


def parse_complaints_page(payload: dict[str, Any]) -> tuple[list[dict[str, Any]], int]:
    """Return (records, total_matching) from one API response."""
    hits = payload.get("hits", {})
    total = hits.get("total", 0)
    if isinstance(total, dict):
        total = total.get("value", 0)
    rows = []
    for hit in hits.get("hits", []):
        src = hit.get("_source", {})
        rows.append({k: src.get(k) for k in COMPLAINT_FIELDS})
    return rows, int(total)


# --------------------------------------------------------------------- enforcement
def _text(el: Tag | None) -> str:
    return " ".join(el.get_text(" ", strip=True).split()) if el else ""


def parse_filed_date(s: str) -> str | None:
    s = s.strip().replace(".", "")
    for fmt in ("%b %d, %Y", "%B %d, %Y"):
        try:
            return datetime.strptime(s.title(), fmt).date().isoformat()
        except ValueError:
            continue
    return None


def _href(a: Tag) -> str:
    value = a.get("href")
    return value if isinstance(value, str) else ""


def _is_action_url(url: str) -> bool:
    path = urlsplit(url).path
    return (
        path.startswith("/enforcement/actions/")
        and path.count("/") == 4
        and "definitions" not in path
    )


def parse_enforcement_listing(url: str, html: str) -> tuple[list[dict[str, Any]], list[str]]:
    soup = BeautifulSoup(html, "lxml")
    records: list[dict[str, Any]] = []
    for art in soup.find_all("article"):
        link = None
        heading = art.find(["h3", "h2"])
        if heading:
            link = heading.find("a", href=True)
        if link is None:
            link = next(
                (a for a in art.find_all("a", href=True) if _is_action_url(urljoin(url, _href(a)))),
                None,
            )
        if link is None:
            continue
        action_url = urljoin(url, _href(link))
        if not _is_action_url(action_url):
            continue
        t = art.find("time")
        blocks = [d for d in art.find_all(["div", "p"]) if not d.find(["div", "p", "h3"])]
        summary = max((_text(b) for b in blocks), key=len, default="")
        records.append(
            {
                "slug": urlsplit(action_url).path.rstrip("/").rsplit("/", 1)[-1],
                "url": action_url,
                "title": _text(link),
                "date_filed": parse_filed_date(_text(t)) if t else None,
                "summary": summary,
            }
        )
    links = []
    for a in soup.find_all("a", href=True):
        target = urljoin(url, _href(a))
        if urlsplit(target).path == "/enforcement/actions/" and "page=" in target:
            links.append(target)
    return records, links


_MONEY = re.compile(r"\$\s?([\d,.]+)\s*(million|billion|thousand)?", re.I)
_SCALE = {"thousand": 1e3, "million": 1e6, "billion": 1e9}


def money_values(sentence: str) -> list[float]:
    out = []
    for num, scale in _MONEY.findall(sentence):
        try:
            value = float(num.replace(",", "").rstrip("."))
        except ValueError:
            continue
        out.append(value * _SCALE.get((scale or "").lower(), 1.0))
    return out


_PENALTY = re.compile(r"penalt", re.I)
_REDRESS = re.compile(r"redress|consumer relief|refund|restitution", re.I)


def _label(after: str, before: str) -> str | None:
    """Which kind of payment a dollar figure is: read the words right after it first
    ("$55 million civil money penalty"), then right before it ("redress of $5 million")."""
    for window in (after, before):
        hits = [(m.start(), "penalty") for m in _PENALTY.finditer(window)]
        hits += [(m.start(), "redress") for m in _REDRESS.finditer(window)]
        if hits:
            # closest keyword to the figure: first in the text after, last in the text before
            return min(hits)[1] if window is after else max(hits)[1]
    return None


def extract_amounts(text: str) -> dict[str, float | None]:
    """Largest civil penalty and redress figure mentioned in an action's summary.

    Sentences often name both ("pay $120 million in redress and a $55 million civil
    money penalty"), so each figure is labelled by the words nearest to it, not by the
    sentence it sits in.
    """
    found: dict[str, float] = {}
    matches = list(_MONEY.finditer(text))
    for i, m in enumerate(matches):
        values = money_values(m.group(0))
        if not values:
            continue
        nxt = matches[i + 1].start() if i + 1 < len(matches) else len(text)
        prev = matches[i - 1].end() if i else 0
        after = text[m.end() : min(nxt, m.end() + 80)]
        before = text[max(prev, m.start() - 60) : m.start()]
        kind = _label(after, before)
        if kind:
            found[kind] = max(found.get(kind, 0.0), values[0])
    return {"civil_penalty_usd": found.get("penalty"), "redress_usd": found.get("redress")}


def parse_enforcement_detail(url: str, html: str) -> dict[str, Any]:
    soup = BeautifulSoup(html, "lxml")
    title = _text(soup.find("h1"))
    details: dict[str, Any] = {}
    for h3 in soup.find_all("h3"):
        label = _text(h3).lower()
        if label not in (
            "forum",
            "docket number",
            "initial filing date",
            "status",
            "products",
            "court",
        ):
            continue
        box = h3.parent
        if box is None:
            continue
        items = [_text(li) for li in box.find_all("li")]
        if label == "products":
            details["products"] = [i.strip("• ").strip() for i in items if i.strip("• ")]
            continue
        value = _text(box).removeprefix(_text(h3)).strip()
        value = value.replace("See status definitions", "").strip()
        details[label.replace(" ", "_")] = value
    main = soup.find("main") or soup
    paragraphs = [_text(p) for p in main.find_all("p")]
    body = " ".join(p for p in paragraphs if len(p) > 80)
    return {
        "url": url,
        "slug": urlsplit(url).path.rstrip("/").rsplit("/", 1)[-1],
        "title": title,
        "forum": details.get("forum"),
        "docket_number": details.get("docket_number"),
        "initial_filing_date": parse_filed_date(details.get("initial_filing_date", "") or ""),
        "status": details.get("status"),
        "products": details.get("products", []),
        **extract_amounts(body),
    }
