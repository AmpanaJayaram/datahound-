"""URL frontier: canonicalisation, de-duplication and crawl scope."""

from __future__ import annotations

import posixpath
import re
from collections import deque
from collections.abc import Iterable
from dataclasses import dataclass, field
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit, urlunsplit

TRACKING_PARAMS = re.compile(r"^(utm_[a-z]+|gclid|fbclid|mc_cid|mc_eid|_ga)$", re.I)
DEFAULT_PORTS = {"http": "80", "https": "443"}


def normalize_url(url: str, base: str | None = None) -> str | None:
    """Return a canonical form of ``url`` or ``None`` if it is not crawlable http(s)."""
    if base:
        url = urljoin(base, url)
    parts = urlsplit(url.strip())
    scheme = parts.scheme.lower()
    if scheme not in ("http", "https") or not parts.hostname:
        return None
    host = parts.hostname.lower()
    port = parts.port
    netloc = host if port is None or str(port) == DEFAULT_PORTS[scheme] else f"{host}:{port}"
    path = parts.path or "/"
    trailing = path.endswith("/")
    path = posixpath.normpath(path)
    if path == ".":
        path = "/"
    if trailing and not path.endswith("/"):
        path += "/"
    query = urlencode(
        sorted(
            (k, v)
            for k, v in parse_qsl(parts.query, keep_blank_values=True)
            if not TRACKING_PARAMS.match(k)
        )
    )
    return urlunsplit((scheme, netloc, path, query, ""))


@dataclass
class Frontier:
    allowed_hosts: set[str]
    allow: list[str] = field(default_factory=list)  # regexes on the full URL; empty = all
    deny: list[str] = field(default_factory=list)
    max_depth: int = 3
    max_pages: int = 1000
    _queue: deque[tuple[str, int]] = field(default_factory=deque, init=False)
    _seen: set[str] = field(default_factory=set, init=False)

    def __post_init__(self) -> None:
        self._allow = [re.compile(p) for p in self.allow]
        self._deny = [re.compile(p) for p in self.deny]

    def in_scope(self, url: str) -> bool:
        host = urlsplit(url).hostname or ""
        if host not in self.allowed_hosts:
            return False
        if any(p.search(url) for p in self._deny):
            return False
        return not self._allow or any(p.search(url) for p in self._allow)

    def add(self, url: str, depth: int = 0, base: str | None = None) -> str | None:
        canon = normalize_url(url, base)
        if (
            canon is None
            or canon in self._seen
            or depth > self.max_depth
            or len(self._seen) >= self.max_pages
            or not self.in_scope(canon)
        ):
            return None
        self._seen.add(canon)
        self._queue.append((canon, depth))
        return canon

    def extend(self, urls: Iterable[str], depth: int, base: str | None = None) -> list[str]:
        return [u for u in (self.add(x, depth, base) for x in urls) if u]

    def pop(self) -> tuple[str, int] | None:
        return self._queue.popleft() if self._queue else None

    def __len__(self) -> int:
        return len(self._queue)

    @property
    def seen(self) -> int:
        return len(self._seen)
