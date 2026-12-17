import asyncio
import json
from typing import ClassVar

import pytest

from datahound.core import (
    Agent,
    AgentOutput,
    Orchestrator,
    Pipeline,
    PipelineError,
    QualityGateError,
    TaskSpec,
)


class Emit(Agent):
    name = "emit"
    calls: ClassVar[int] = 0

    async def run(self, ctx, inputs):
        Emit.calls += 1
        await asyncio.sleep(self.params.get("sleep", 0))
        return AgentOutput(artifacts={"rows": [{"v": v} for v in self.params.get("v", [1])]})


class Sum(Agent):
    name = "sum"

    async def run(self, ctx, inputs):
        rows = inputs.get("rows")
        return AgentOutput(artifacts={"total": {"sum": sum(r["v"] for r in rows)}})


class FanOut(Agent):
    name = "fanout"

    async def run(self, ctx, inputs):
        return AgentOutput(
            spawn=[
                TaskSpec(f"{ctx.task_id}.c{i}", "emit", {"v": [i]}, needs=[ctx.task_id])
                for i in range(1, 4)
            ]
        )


class Flaky(Agent):
    name = "flaky"
    fails: ClassVar[int] = 0

    async def run(self, ctx, inputs):
        if Flaky.fails < 1:
            Flaky.fails += 1
            raise RuntimeError("transient")
        return AgentOutput(artifacts={"rows": [{"v": 10}]})


class Gate(Agent):
    name = "gate"
    calls: ClassVar[int] = 0

    async def run(self, ctx, inputs):
        Gate.calls += 1
        raise QualityGateError("bad data")


REG = {c.name: c for c in (Emit, Sum, FanOut, Flaky, Gate)}


def orch(tmp_path, **kw):
    return Orchestrator(REG, runs_dir=tmp_path / "runs", cache_dir=tmp_path / "cache", **kw)


def test_validation_catches_cycles_and_unknowns():
    with pytest.raises(PipelineError, match="cycle"):
        Pipeline(
            "p", [TaskSpec("a", "emit", needs=["b"]), TaskSpec("b", "emit", needs=["a"])]
        ).validate(REG)
    with pytest.raises(PipelineError, match="unknown agent"):
        Pipeline("p", [TaskSpec("a", "nope")]).validate(REG)
    with pytest.raises(PipelineError, match="unknown task"):
        Pipeline("p", [TaskSpec("a", "emit", needs=["zz"])]).validate(REG)


async def test_parallel_execution(tmp_path):
    p = Pipeline("p", [TaskSpec(f"t{i}", "emit", {"sleep": 0.3}, cache=False) for i in range(4)])
    m = await orch(tmp_path, max_parallel=4).run(p)
    assert m["status"] == "succeeded"
    # all four started before any finished: they ran together (timing-free, so CI-safe)
    events = [
        json.loads(line)
        for line in (tmp_path / "runs" / m["run_id"] / "events.jsonl").read_text().splitlines()
    ]
    kinds = [e["event"] for e in events if e["event"] in ("task_started", "task_succeeded")]
    assert kinds[:4] == ["task_started"] * 4


async def test_dynamic_fanout_dependents_see_whole_family(tmp_path):
    p = Pipeline("p", [TaskSpec("fan", "fanout"), TaskSpec("sum", "sum", needs=["fan"])])
    o = orch(tmp_path)
    m = await o.run(p)
    assert m["status"] == "succeeded"
    assert o.artifact("sum", "total") == {"sum": 6}
    assert m["tasks"]["fan.c2"]["parent"] == "fan"


async def test_retry_then_success(tmp_path):
    Flaky.fails = 0
    m = await orch(tmp_path).run(Pipeline("p", [TaskSpec("f", "flaky", retries=2)]))
    assert m["tasks"]["f"]["status"] == "succeeded" and m["tasks"]["f"]["attempts"] == 2


async def test_quality_gate_is_not_retried_and_skips_downstream(tmp_path):
    Gate.calls = 0
    p = Pipeline("p", [TaskSpec("g", "gate", retries=3), TaskSpec("s", "sum", needs=["g"])])
    m = await orch(tmp_path).run(p)
    assert Gate.calls == 1
    assert m["tasks"]["g"]["error"].startswith("quality_gate")
    assert m["tasks"]["s"]["status"] == "skipped" and m["status"] == "failed"


async def test_cache_restores_tasks_and_their_spawned_children(tmp_path):
    def p():
        return Pipeline("p", [TaskSpec("fan", "fanout"), TaskSpec("sum", "sum", needs=["fan"])])

    Emit.calls = 0
    await orch(tmp_path).run(p())
    first = Emit.calls
    o2 = orch(tmp_path)
    m = await o2.run(p())
    assert Emit.calls == first  # nothing re-ran
    assert m["counts"] == {"cached": 5}
    assert o2.artifact("sum", "total") == {"sum": 6}


async def test_manifest_records_lineage(tmp_path):
    p = Pipeline("p", [TaskSpec("e", "emit", {"v": [2, 3]}), TaskSpec("s", "sum", needs=["e"])])
    o = orch(tmp_path)
    m = await o.run(p)
    assert "e.rows" in m["tasks"]["s"]["inputs"]
    assert (o.run_dir / "manifest.json").exists() and (o.run_dir / "events.jsonl").exists()
