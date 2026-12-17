"""Entity resolution helpers: matching company names across sources.

Complaint data says ``JPMORGAN CHASE & CO.``; enforcement pages say
``JPMorgan Chase Bank, N.A.``. We normalise legal suffixes and punctuation, then match on
exact keys or on token containment (at least two shared tokens), which is precise enough
to avoid joining "Capital One" to "One Main".
"""

from __future__ import annotations

import re
from collections.abc import Iterable

_SUFFIXES = {
    "inc",
    "incorporated",
    "llc",
    "l l c",
    "ltd",
    "limited",
    "corp",
    "corporation",
    "co",
    "company",
    "na",
    "n a",
    "national association",
    "plc",
    "lp",
    "llp",
    "holdings",
    "holding",
    "the",
    "dba",
    "fsb",
    "group",
}
_SUFFIX_TOKENS = {s for s in _SUFFIXES if " " not in s}


def company_key(name: str | None) -> str:
    if not name:
        return ""
    s = name.lower().replace("&", " and ").replace("n.a.", " na ")
    s = re.sub(r"[^a-z0-9 ]+", " ", s)
    s = re.sub(r"\bnational association\b", " ", s)
    tokens = [t for t in s.split() if t not in _SUFFIX_TOKENS]
    # "and" left dangling at either end after suffix removal ("Inc. and") adds nothing
    while tokens and tokens[-1] == "and":
        tokens.pop()
    while tokens and tokens[0] == "and":
        tokens.pop(0)
    return " ".join(tokens)


def split_respondents(title: str) -> list[str]:
    """Split an enforcement-action title into individual respondent names."""
    parts = re.split(r";|\bet al\b", title)
    out: list[str] = []
    for part in parts:
        part = re.sub(r"^\s*and\s+", "", part.strip(), flags=re.I)
        part = re.split(r"\s+d/?b/?a\s+", part, flags=re.I)[0]
        part = part.strip(" ,.")
        if part:
            out.append(part)
    return out


def names_match(a: str, b: str) -> bool:
    ka, kb = company_key(a), company_key(b)
    if not ka or not kb:
        return False
    if ka == kb:
        return True
    ta, tb = set(ka.split()), set(kb.split())
    small, big = (ta, tb) if len(ta) <= len(tb) else (tb, ta)
    return len(small) >= 2 and small <= big


def best_match(name: str, candidates: Iterable[str]) -> str | None:
    """Return the candidate that matches ``name``, preferring exact keys."""
    key = company_key(name)
    fuzzy: str | None = None
    for cand in candidates:
        if company_key(cand) == key and key:
            return cand
        if fuzzy is None and names_match(name, cand):
            fuzzy = cand
    return fuzzy
