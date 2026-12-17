"""Grounding check: every number in a piece of prose must come from the facts.

LLM-written summaries fail in a specific, dangerous way: they look right and contain one
invented figure. This module pulls every number out of the prose (counts, percentages,
dollar amounts, multipliers) and checks each against the numbers in the facts, allowing
only the rounding the prose itself shows ("4.6x" matches 4.63, "$55M" matches 55,000,000).
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any

_SCALES = {"k": 1e3, "thousand": 1e3, "m": 1e6, "million": 1e6, "b": 1e9, "billion": 1e9}
_NUM = re.compile(
    r"(?P<money>\$)?\s?(?P<num>\d[\d,]*(?:\.\d+)?)\s?"
    r"(?P<scale>thousand|million|billion|[kmb](?![a-z]))?\s?"
    r"(?P<unit>%|x(?![a-z])|times\b|percentage points?\b|pp\b)?",
    re.I,
)
_IGNORE = [
    re.compile(r"\b\d{4}-\d{2}(?:-\d{2})?\b"),  # ISO dates and months
    re.compile(r"\b(?:19|20)\d{2}\b"),  # bare years
    re.compile(r"^\s*\d+\.\s", re.M),  # ordered-list markers
    re.compile(r"\[\d+\]"),  # footnote markers
    re.compile(r"\b(?:top|last|first|next|past|prior)\s+\d+\b", re.I),  # "top 10", "last 6"
    re.compile(r"\b\d+\s+(?:months?|weeks?|days?|years?)\b", re.I),
    re.compile(r"\bRFC\s?\d+\b|\bv\d+(?:\.\d+)*\b", re.I),
    re.compile(r"https?://\S+"),
]


@dataclass
class Mention:
    text: str
    value: float
    tolerance: float
    kind: str  # count | pct | money | ratio


@dataclass
class GroundingReport:
    mentions: list[Mention] = field(default_factory=list)
    ungrounded: list[str] = field(default_factory=list)

    @property
    def score(self) -> float:
        return 1.0 if not self.mentions else 1 - len(self.ungrounded) / len(self.mentions)

    def to_dict(self) -> dict[str, Any]:
        return {
            "numbers_checked": len(self.mentions),
            "ungrounded": self.ungrounded,
            "score": round(self.score, 4),
        }


def extract_numbers(text: str) -> list[Mention]:
    for pat in _IGNORE:
        text = pat.sub(" ", text)
    out = []
    for m in _NUM.finditer(text):
        raw = m.group("num").rstrip(".,")
        digits = raw.replace(",", "")
        decimals = len(digits.split(".")[1]) if "." in digits else 0
        value = float(digits)
        scale = _SCALES.get((m.group("scale") or "").lower(), 1.0)
        unit = (m.group("unit") or "").lower()
        kind = (
            "money"
            if m.group("money")
            else "pct"
            if unit in ("%", "pp") or unit.startswith("percentage")
            else "ratio"
            if unit in ("x", "times")
            else "count"
        )
        tol = 0.5 * 10 ** (-decimals) * scale
        if scale > 1 and decimals == 0:
            tol = max(tol, 0.05 * value * scale)  # "$55M" is a rounded figure
        out.append(Mention(m.group(0).strip(), value * scale, tol, kind))
    return out


def fact_numbers(facts: Any) -> list[float]:
    found: list[float] = []

    def walk(x: Any) -> None:
        if isinstance(x, bool):
            return
        if isinstance(x, int | float):
            found.extend((float(x), abs(float(x))))  # prose says "down 4.5%" for -4.5
        elif isinstance(x, str):  # numbers inside names ("7-Eleven") are grounded too
            found.extend(m.value for m in extract_numbers(x))
        elif isinstance(x, dict):
            for v in x.values():
                walk(v)
        elif isinstance(x, list | tuple):
            for v in x:
                walk(v)

    walk(facts)
    return found


def _candidates(value: float, kind: str) -> Iterable[float]:
    yield value
    if kind == "pct":
        yield value / 100  # "12.5%" may be stored as 0.125


def check_grounding(text: str, facts: Any) -> GroundingReport:
    allowed = fact_numbers(facts)
    report = GroundingReport(mentions=extract_numbers(text))
    for m in report.mentions:
        tol_frac = m.tolerance / 100 if m.kind == "pct" else None
        ok = False
        for cand in _candidates(m.value, m.kind):
            tol = tol_frac if (tol_frac is not None and cand != m.value) else m.tolerance
            if any(abs(cand - a) <= tol + 1e-9 for a in allowed):
                ok = True
                break
        if not ok:
            report.ungrounded.append(m.text)
    return report
