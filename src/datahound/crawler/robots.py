"""robots.txt parsing and matching per RFC 9309.

Python's ``urllib.robotparser`` ignores ``*`` and ``$`` wildcards and uses first-match
instead of longest-match precedence, so real-world files such as consumerfinance.gov's
(``Disallow: *form-id=*``) are evaluated incorrectly. This module implements the RFC:

* groups are selected by the most specific matching user-agent token, falling back to ``*``;
* the longest matching rule wins; on a tie, ``Allow`` wins;
* ``*`` matches any sequence and a trailing ``$`` anchors the end of the path;
* ``/robots.txt`` itself is always allowed.
"""

from __future__ import annotations

import contextlib
import re
from dataclasses import dataclass, field
from urllib.parse import unquote, urlsplit

MAX_ROBOTS_BYTES = 500 * 1024  # RFC 9309 section 2.5


@dataclass(frozen=True)
class Rule:
    allow: bool
    pattern: str
    regex: re.Pattern[str]

    @property
    def specificity(self) -> int:
        return len(self.pattern)


def _compile(pattern: str) -> re.Pattern[str]:
    anchored = pattern.endswith("$")
    body = pattern[:-1] if anchored else pattern
    regex = "".join(".*" if ch == "*" else re.escape(ch) for ch in body)
    return re.compile(regex + ("$" if anchored else ""))


def _norm(path: str) -> str:
    # Compare in decoded form so %7E and ~ match, as the RFC asks.
    return unquote(path)


@dataclass
class _Group:
    agents: list[str] = field(default_factory=list)
    rules: list[Rule] = field(default_factory=list)
    crawl_delay: float | None = None


@dataclass
class RobotsPolicy:
    """Decision object for one origin."""

    groups: list[_Group] = field(default_factory=list)
    sitemaps: list[str] = field(default_factory=list)
    mode: str = "parsed"  # parsed | allow_all | disallow_all

    @classmethod
    def allow_all(cls) -> RobotsPolicy:
        return cls(mode="allow_all")

    @classmethod
    def disallow_all(cls) -> RobotsPolicy:
        return cls(mode="disallow_all")

    @classmethod
    def from_status(cls, status: int, body: str) -> RobotsPolicy:
        """Apply RFC 9309 section 2.3.1 status handling."""
        if 200 <= status < 300:
            return cls.parse(body)
        if 400 <= status < 500:
            return cls.allow_all()  # "unavailable": crawler may access any resource
        return cls.disallow_all()  # "unreachable": assume complete disallow

    @classmethod
    def parse(cls, text: str) -> RobotsPolicy:
        policy = cls()
        current: _Group | None = None
        last_was_agent = False
        for raw in text[:MAX_ROBOTS_BYTES].splitlines():
            line = raw.split("#", 1)[0].strip()
            if not line or ":" not in line:
                continue
            key, value = (part.strip() for part in line.split(":", 1))
            key = key.lower()
            if key == "user-agent":
                if current is None or not last_was_agent:
                    current = _Group()
                    policy.groups.append(current)
                current.agents.append(value.lower())
                last_was_agent = True
                continue
            last_was_agent = False
            if key == "sitemap":
                policy.sitemaps.append(value)
                continue
            if current is None:
                continue
            if key in ("allow", "disallow"):
                if not value:
                    continue  # empty Disallow means nothing is disallowed
                current.rules.append(Rule(key == "allow", value, _compile(_norm(value))))
            elif key == "crawl-delay":
                with contextlib.suppress(ValueError):
                    current.crawl_delay = float(value)
        return policy

    def _group_for(self, user_agent: str) -> _Group | None:
        token = user_agent.split("/", 1)[0].strip().lower()
        matched = [g for g in self.groups if token and token in g.agents]
        if not matched:
            matched = [g for g in self.groups if "*" in g.agents]
        if not matched:
            return None
        merged = _Group(agents=[a for g in matched for a in g.agents])
        for g in matched:
            merged.rules.extend(g.rules)
            if g.crawl_delay is not None:
                merged.crawl_delay = max(merged.crawl_delay or 0.0, g.crawl_delay)
        return merged

    def can_fetch(self, url: str, user_agent: str) -> bool:
        parts = urlsplit(url)
        path = parts.path or "/"
        if path == "/robots.txt":
            return True
        if self.mode == "allow_all":
            return True
        if self.mode == "disallow_all":
            return False
        target = _norm(path + (f"?{parts.query}" if parts.query else ""))
        group = self._group_for(user_agent)
        if group is None:
            return True
        best: Rule | None = None
        for rule in group.rules:
            if rule.regex.match(target) and (
                best is None
                or rule.specificity > best.specificity
                or (rule.specificity == best.specificity and rule.allow and not best.allow)
            ):
                best = rule
        return True if best is None else best.allow

    def crawl_delay(self, user_agent: str) -> float | None:
        if self.mode != "parsed":
            return None
        group = self._group_for(user_agent)
        return group.crawl_delay if group else None
