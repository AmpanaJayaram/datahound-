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
