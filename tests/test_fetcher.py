import random

import httpx

from datahound.crawler import FetchPolicy, PoliteFetcher


def make(handler, **policy):
    slept: list[float] = []

    async def sleep(s):
        slept.append(s)

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    pol = FetchPolicy(requests_per_second=1000, backoff_base=0.01, **policy)
    return PoliteFetcher(pol, client=client, sleep=sleep, rng=random.Random(0)), slept


ROBOTS = "User-agent: *\nDisallow: /private/\n"


async def test_retries_then_succeeds_and_honours_retry_after():
    calls = {"n": 0}

    def handler(req):
        if req.url.path == "/robots.txt":
            return httpx.Response(200, text=ROBOTS)
        calls["n"] += 1
        if calls["n"] == 1:
            return httpx.Response(429, headers={"Retry-After": "3"})
        if calls["n"] == 2:
            return httpx.Response(503)
        return httpx.Response(200, json={"ok": True})

    f, slept = make(handler)
    async with f:
        res = await f.get("https://e.com/data", {"q": "x"})
    assert res.ok and res.json() == {"ok": True} and res.attempts == 3
    assert any(s >= 3 for s in slept)
    assert f.stats["retries"] == 2 and f.stats["status_429"] == 1


async def test_gives_up_and_does_not_retry_404():
    def handler(req):
        if req.url.path == "/robots.txt":
            return httpx.Response(404)
        if req.url.path == "/missing":
            return httpx.Response(404)
        return httpx.Response(500)

    f, _ = make(handler, max_retries=2)
    async with f:
        missing = await f.get("https://e.com/missing")
        broken = await f.get("https://e.com/broken")
    assert missing.status == 404 and missing.attempts == 1
    assert not broken.ok and broken.attempts == 3 and broken.error == "http_500"


async def test_network_errors_are_retried():
    calls = {"n": 0}

    def handler(req):
        if req.url.path == "/robots.txt":
            return httpx.Response(404)
        calls["n"] += 1
        if calls["n"] < 3:
            raise httpx.ConnectError("boom")
        return httpx.Response(200, text="ok")

    f, _ = make(handler)
    async with f:
        res = await f.get("https://e.com/x")
    assert res.ok and f.stats["network_errors"] == 2


async def test_robots_blocks_disallowed_urls():
    seen = []

    def handler(req):
        seen.append(req.url.path)
        return httpx.Response(200, text=ROBOTS if req.url.path == "/robots.txt" else "hi")

    f, _ = make(handler)
    async with f:
        res = await f.get("https://e.com/private/x")
    assert res.error == "robots_disallowed" and "/private/x" not in seen


async def test_cache_revalidates_with_etag(tmp_path):
    def handler(req):
        if req.url.path == "/robots.txt":
            return httpx.Response(404)
        if req.headers.get("If-None-Match") == '"v1"':
            return httpx.Response(304)
        return httpx.Response(200, text="body", headers={"ETag": '"v1"'})

    f, _ = make(handler, cache_dir=str(tmp_path))
    async with f:
        first = await f.get("https://e.com/page")
        second = await f.get("https://e.com/page")
    assert first.text == second.text == "body"
    assert second.from_cache and f.stats["cache_revalidated"] == 1


async def test_max_bytes_cap():
    def handler(req):
        if req.url.path == "/robots.txt":
            return httpx.Response(404)
        return httpx.Response(200, content=b"x" * 5000)

    f, _ = make(handler, max_bytes=1000)
    async with f:
        res = await f.get("https://e.com/huge")
    assert res.error == "too_large"
