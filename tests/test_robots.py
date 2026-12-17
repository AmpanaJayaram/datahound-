from datahound.crawler import RobotsPolicy

CFPB_LIKE = """
User-agent: *
Disallow: /?page=
Disallow: *form-id=*
Disallow: /admin/
Allow: /admin/public/
Crawl-delay: 2

User-agent: BadBot
Disallow: /
"""

UA = "DataHound/0.1"


def test_wildcards_that_stdlib_robotparser_gets_wrong():
    p = RobotsPolicy.parse(CFPB_LIKE)
    assert not p.can_fetch("https://x.gov/search/?form-id=3&q=a", UA)
    assert p.can_fetch("https://x.gov/enforcement/actions/?page=2", UA)
    assert not p.can_fetch("https://x.gov/?page=2", UA)


def test_longest_match_wins_and_allow_wins_ties():
    p = RobotsPolicy.parse(CFPB_LIKE)
    assert not p.can_fetch("https://x.gov/admin/secret", UA)
    assert p.can_fetch("https://x.gov/admin/public/page", UA)
    tie = RobotsPolicy.parse("User-agent: *\nDisallow: /a\nAllow: /a\n")
    assert tie.can_fetch("https://x.gov/a", UA)


def test_end_anchor():
    p = RobotsPolicy.parse("User-agent: *\nDisallow: /*.pdf$\n")
    assert not p.can_fetch("https://x.gov/files/a.pdf", UA)
    assert p.can_fetch("https://x.gov/files/a.pdf?download=1", UA)


def test_specific_agent_group_and_crawl_delay():
    p = RobotsPolicy.parse(CFPB_LIKE)
    assert not p.can_fetch("https://x.gov/anything", "BadBot/2.0")
    assert p.crawl_delay(UA) == 2


def test_status_codes():
    assert RobotsPolicy.from_status(404, "").can_fetch("https://x.gov/a", UA)
    assert not RobotsPolicy.from_status(503, "").can_fetch("https://x.gov/a", UA)
    assert RobotsPolicy.disallow_all().can_fetch("https://x.gov/robots.txt", UA)


def test_percent_encoding_is_compared_decoded():
    p = RobotsPolicy.parse("User-agent: *\nDisallow: /~joe/\n")
    assert not p.can_fetch("https://x.gov/%7Ejoe/index.html", UA)
