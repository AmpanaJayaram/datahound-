from datetime import date

from datahound.bench.fakesite import FakeCFPB, synth_actions
from datahound.sources import cfpb
from datahound.text import best_match, company_key, names_match, split_respondents

LISTING = """<main><article><p>Date filed: <time>AUG 21, 2025</time></p>
<h3><a href="/enforcement/actions/block-inc-2025/">Block, Inc.</a></h3>
<div>The CFPB ordered Block to pay $75 million in redress and a $55 million penalty.</div>
</article><a href="?page=2">Next</a><a href="/about-us/">About</a></main>"""

DETAIL = """<main><h1>Block, Inc.</h1>
<p>On January 16, 2025, the CFPB issued an order against Block, Inc. The order requires
Block to pay up to $120 million in redress to consumers and a $55 million civil money
penalty.</p>
<div><h3>Forum</h3>Administrative</div><div><h3>Docket number</h3>2025-CFPB-0001</div>
<div><h3>Initial filing date</h3>JAN 16, 2025</div><div><h3>Status</h3>Active
See status definitions</div><div><h3>Products</h3><ul><li>Payments</li><li>Prepaid</li></ul>
</div></main>"""


def test_parse_listing():
    recs, links = cfpb.parse_enforcement_listing(
        "https://www.consumerfinance.gov/enforcement/actions/", LISTING
    )
    assert recs[0]["slug"] == "block-inc-2025"
    assert recs[0]["date_filed"] == "2025-08-21"
    assert "$55 million" in recs[0]["summary"]
    assert links == ["https://www.consumerfinance.gov/enforcement/actions/?page=2"]


def test_parse_detail_and_amounts():
    d = cfpb.parse_enforcement_detail("https://x.gov/enforcement/actions/block-inc/", DETAIL)
    assert d["civil_penalty_usd"] == 55e6 and d["redress_usd"] == 120e6
    assert d["initial_filing_date"] == "2025-01-16"
    assert d["products"] == ["Payments", "Prepaid"] and d["status"] == "Active"


def test_parse_complaints_page_and_query():
    rows, total = cfpb.parse_complaints_page(
        {
            "hits": {
                "total": {"value": 2},
                "hits": [{"_source": {"complaint_id": 1, "extra": "dropped"}}],
            }
        }
    )
    assert total == 2 and rows[0]["complaint_id"] == 1 and "extra" not in rows[0]
    q = cfpb.complaints_query("P", date(2025, 1, 1), date(2025, 2, 1), 0, 100)
    assert q["date_received_max"] == "2025-02-01" and q["no_aggs"] == "true"


def test_fake_site_matches_real_parsers():
    site = FakeCFPB(actions=synth_actions(30))
    _, _, body = site.handle("/enforcement/actions/?page=2")
    recs, links = cfpb.parse_enforcement_listing(
        "http://h/enforcement/actions/?page=2", body.decode()
    )
    assert len(recs) == 5 and links == []


def test_company_matching():
    assert company_key("JPMORGAN CHASE & CO.") == company_key("JPMorgan Chase and Co")
    assert names_match("Block, Inc.", "BLOCK INC")
    assert names_match("Coinbase Global, Inc.", "Coinbase Global")
    assert not names_match("Capital One", "OneMain Financial")
    assert not names_match("Bank of America", "America First")
    assert (
        best_match("PayPal Holdings, Inc.", ["Block, Inc.", "PAYPAL HOLDINGS INC"])
        == "PAYPAL HOLDINGS INC"
    )
    assert split_respondents("Acme LLC; Beta Corp. d/b/a Beta Pay et al.") == [
        "Acme LLC",
        "Beta Corp",
    ]
