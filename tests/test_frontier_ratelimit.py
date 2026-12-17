import pytest

from datahound.crawler import Frontier, HostRateLimiter, normalize_url, parse_retry_after


def test_normalize_url():
    assert (
        normalize_url("HTTPS://Example.com:443/a/../b/?utm_source=x&b=2&a=1#frag")
        == "https://example.com/b/?a=1&b=2"
    )
    assert normalize_url("mailto:a@b.c") is None
    assert normalize_url("page?x=1", base="https://e.com/dir/") == "https://e.com/dir/page?x=1"


def test_frontier_scope_dedupe_depth_and_limit():
    f = Frontier({"e.com"}, deny=[r"/private/"], max_depth=1, max_pages=3)
    assert f.add("https://e.com/a")
    assert f.add("https://e.com/a?utm_medium=z") is None  # same page after normalising
    assert f.add("https://other.com/a") is None
    assert f.add("https://e.com/private/x") is None
    assert f.add("https://e.com/deep", depth=2) is None
    assert f.add("https://e.com/b") and f.add("https://e.com/c")
    assert f.add("https://e.com/d") is None  # max_pages
    assert f.seen == 3


def test_retry_after_parsing():
    assert parse_retry_after("7") == 7
    assert parse_retry_after("Wed, 21 Oct 2015 07:28:10 GMT", now=1445412480.0) == 10
    assert parse_retry_after("soon") is None


class FakeClock:
    def __init__(self):
        self.t = 0.0
        self.slept: list[float] = []

    def __call__(self):
        return self.t

    async def sleep(self, s):
        self.slept.append(s)
        self.t += s


async def test_rate_limiter_spaces_requests_and_backs_off():
    clock = FakeClock()
    lim = HostRateLimiter(2.0, clock=clock, sleep=clock.sleep)
    for _ in range(3):
        await lim.acquire("h")
    assert clock.t == pytest.approx(1.0)  # 0, 0.5, 1.0
    lim.penalize("h", retry_after=5)
    assert lim.interval("h") == pytest.approx(1.0)
    await lim.acquire("h")
    assert clock.t >= 5
    for _ in range(50):
        lim.reward("h")
    assert lim.interval("h") == pytest.approx(0.5)  # never below the base rate
    lim.set_crawl_delay("h", 3)
    assert lim.interval("h") == 3
