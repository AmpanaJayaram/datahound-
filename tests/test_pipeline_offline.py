"""The production pipeline end to end, against a local fake of the CFPB site."""

import json

from datahound.agents import REGISTRY
from datahound.bench import DEFAULT_SPIKES, default_site, offline_pipeline
from datahound.cli import main
from datahound.core import Orchestrator


async def test_full_pipeline_offline(tmp_path):
    with default_site() as site:
        o = Orchestrator(REGISTRY, runs_dir=tmp_path, cache_dir=None)
        m = await o.run(offline_pipeline(site.url))
        assert site.counters["robots_violations"] == 0
    assert m["status"] == "succeeded", m["counts"]
    assert m["counts"]["succeeded"] >= 10  # 9 tasks plus spawned detail tasks
    spikes = {(s["entity"], s["month"]) for s in o.artifact("spikes", "spikes")}
    assert {(c, mth) for c, mth, _ in DEFAULT_SPIKES} <= spikes  # every injected spike found
    facts = o.artifact("report", "facts")
    assert facts["enforcement"]["companies_linked"] > 0
    assert o.artifact("critic", "critic_report")["score"] == 1.0
    assert o.artifact("report", "monthly.png")[:4] == b"\x89PNG"


async def test_pipeline_survives_a_flaky_site(tmp_path):
    from datahound.bench.fakesite import Faults

    with default_site(Faults(error_rate=0.2, seed=4), months=18) as site:
        o = Orchestrator(REGISTRY, runs_dir=tmp_path, cache_dir=None)
        m = await o.run(offline_pipeline(site.url, months=18))
        assert site.counters["served_503"] > 0
    assert m["status"] == "succeeded", m["counts"]


def test_cli_agents_lists_all(capsys):
    assert main(["agents"]) == 0
    out = capsys.readouterr().out
    assert len(out.strip().splitlines()) == 10


def test_cli_run_publishes(tmp_path, monkeypatch):
    import datahound.cli as cli

    with default_site() as site:
        pipe = offline_pipeline(site.url)
        monkeypatch.setattr(cli.Pipeline, "from_yaml", classmethod(lambda cls, p: pipe))
        code = main(
            [
                "run",
                "x.yaml",
                "--runs-dir",
                str(tmp_path / "r"),
                "--no-cache",
                "--publish",
                str(tmp_path / "pub"),
            ]
        )
    assert code == 0
    pub = tmp_path / "pub"
    for name in ("brief.md", "facts.json", "monthly.png", "manifest.json", "RUN.md"):
        assert (pub / name).exists(), name
    assert json.loads((pub / "critic_report.json").read_text())["passed"]


async def test_collector_gets_everything_when_the_server_ignores_offsets(tmp_path):
    from datahound.agents.collectors import CFPBComplaintsCollector
    from datahound.bench.fakesite import API_PATH, FakeCFPB, synth_complaints
    from datahound.core import AgentContext, Inputs

    rows = synth_complaints(months=3, seed=5)
    with FakeCFPB(rows, max_page_size=100) as site:
        agent = CFPBComplaintsCollector(
            api_url=site.url + API_PATH, months=3, end="2026-12-01", page_size=1000
        )
        ctx = AgentContext(
            "r",
            "t",
            {"fetch": {"requests_per_second": 500}},
            None,
            __import__("logging").getLogger("t"),
        )
        out = await agent.run(ctx, Inputs({}))
    got = out.artifacts["complaints_raw"]
    assert len(got) == len(rows) == len({r["complaint_id"] for r in got})
    assert out.metrics["failed_pages"] == 0
    assert out.metrics["available"] == len(rows)


async def _collect(site, months=3):
    from datahound.agents.collectors import CFPBComplaintsCollector
    from datahound.bench.fakesite import API_PATH
    from datahound.core import AgentContext, Inputs

    agent = CFPBComplaintsCollector(
        api_url=site.url + API_PATH, months=months, end="2026-12-01", page_size=1000
    )
    ctx = AgentContext(
        "r",
        "t",
        {"fetch": {"requests_per_second": 500}},
        None,
        __import__("logging").getLogger("t"),
    )
    return await agent.run(ctx, Inputs({}))


async def test_collector_pages_a_day_too_big_for_one_page_with_search_after(tmp_path):
    """A mass-complaint day (more rows than one page, offsets ignored) still comes back whole."""
    from datahound.bench.fakesite import FakeCFPB, synth_complaints

    rows = synth_complaints(months=3, seed=5)
    for r in rows[:450]:  # pile 450 complaints onto one day
        r["date_received"] = "2026-10-15T12:00:00-05:00"
    with FakeCFPB(rows, max_page_size=100) as site:
        out = await _collect(site)
    got = out.artifacts["complaints_raw"]
    assert len(got) == len(rows) == len({r["complaint_id"] for r in got})
    assert out.metrics["available"] == len(rows)


async def test_collector_reports_the_gap_when_cursors_are_unavailable(tmp_path):
    from datahound.bench.fakesite import FakeCFPB, synth_complaints

    rows = synth_complaints(months=3, seed=5)
    for r in rows[:450]:
        r["date_received"] = "2026-10-15T12:00:00-05:00"
    with FakeCFPB(rows, max_page_size=100, supports_search_after=False) as site:
        out = await _collect(site)
    got = out.artifacts["complaints_raw"]
    busy = sum(r["date_received"].startswith("2026-10-15") for r in rows)
    assert len(got) == len(rows) - (busy - 200)  # a page from each end: the gap shows
    assert out.metrics["available"] == len(rows)


async def test_collector_finishes_a_day_deeper_than_the_result_window(tmp_path):
    """Past the index's result window, the rest of the day comes from the other end."""
    from datahound.bench.fakesite import FakeCFPB, synth_complaints

    rows = synth_complaints(months=3, seed=5)
    for r in rows[:900]:
        r["date_received"] = "2026-10-15T12:00:00-05:00"
    with FakeCFPB(rows, max_page_size=100, max_result_window=500) as site:
        out = await _collect(site)
    got = out.artifacts["complaints_raw"]
    assert len(got) == len(rows) == len({r["complaint_id"] for r in got})
