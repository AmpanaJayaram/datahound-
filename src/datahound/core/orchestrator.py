"""The orchestrator: runs a pipeline of agents as a dynamic DAG.

Features
--------
* **DAG validation** — unknown dependencies and cycles fail before anything runs.
* **Parallelism** — independent tasks run concurrently (``max_parallel``).
* **Dynamic fan-out** — an agent may spawn follow-up tasks at run time. A task is
  *settled* only when it and every task it spawned have finished, and its dependents
  see the artifacts of the whole family. This is how one agent can decide, from data,
  how much work another agent does next.
* **Retries and timeouts** per task; data-contract failures (``QualityGateError``)
  are not retried and stop everything downstream.
* **Content-addressed caching** — a task whose agent version, parameters and input
  hashes are unchanged is restored from cache instead of re-run.
* **Lineage** — ``manifest.json`` records, for every task, its status, attempts,
  timings, metrics, parent, and the hash of every artifact it read and wrote.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import time
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import yaml

from .agent import Agent, AgentContext, AgentOutput, Inputs, QualityGateError, TaskSpec
from .artifacts import Artifact, ArtifactStore

log = logging.getLogger("datahound")


class PipelineError(ValueError):
    pass


@dataclass
class Pipeline:
    name: str
    tasks: list[TaskSpec]
    settings: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_yaml(cls, path: str | Path) -> Pipeline:
        doc = yaml.safe_load(Path(path).read_text())
        tasks = [
            TaskSpec(
                id=t["id"],
                agent=t["agent"],
                params=t.get("with", {}) or {},
                needs=list(t.get("needs", []) or []),
                retries=int(t.get("retries", 1)),
                timeout=t.get("timeout"),
                cache=bool(t.get("cache", True)),
            )
            for t in doc["tasks"]
        ]
        return cls(doc.get("name", Path(path).stem), tasks, doc.get("settings", {}) or {})

    def validate(self, registry: dict[str, type[Agent]]) -> None:
        ids = [t.id for t in self.tasks]
        if len(ids) != len(set(ids)):
            raise PipelineError("duplicate task ids")
        known = set(ids)
        for t in self.tasks:
            if t.agent not in registry:
                raise PipelineError(f"task {t.id!r}: unknown agent {t.agent!r}")
            for dep in t.needs:
                if dep not in known:
                    raise PipelineError(f"task {t.id!r} needs unknown task {dep!r}")
        # Kahn's algorithm for cycle detection
        indeg = {t.id: len(t.needs) for t in self.tasks}
        children: dict[str, list[str]] = {t.id: [] for t in self.tasks}
        for t in self.tasks:
            for dep in t.needs:
                children[dep].append(t.id)
        ready = [i for i, d in indeg.items() if d == 0]
        seen = 0
        while ready:
            node = ready.pop()
            seen += 1
            for child in children[node]:
                indeg[child] -= 1
                if indeg[child] == 0:
                    ready.append(child)
        if seen != len(self.tasks):
            raise PipelineError("pipeline has a dependency cycle")


@dataclass
class TaskRecord:
    spec: TaskSpec
    parent: str | None = None
    status: str = "pending"  # pending|running|succeeded|cached|failed|skipped
    attempts: int = 0
    started: float | None = None
    finished: float | None = None
    error: str | None = None
    fingerprint: str | None = None
    artifacts: dict[str, Artifact] = field(default_factory=dict)
    inputs: dict[str, str] = field(default_factory=dict)  # "task.artifact" -> sha256
    metrics: dict[str, Any] = field(default_factory=dict)
    children: list[str] = field(default_factory=list)
    spawned: list[TaskSpec] = field(default_factory=list)

    @property
    def done(self) -> bool:
        return self.status in ("succeeded", "cached", "failed", "skipped")

    @property
    def ok(self) -> bool:
        return self.status in ("succeeded", "cached")


class Orchestrator:
    def __init__(
        self,
        registry: dict[str, type[Agent]],
        runs_dir: str | Path = "runs",
        cache_dir: str | Path | None = ".cache/tasks",
        llm: Any = None,
        max_parallel: int = 4,
        run_id: str | None = None,
    ) -> None:
        self.registry = registry
        self.run_id = run_id or datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ-") + uuid.uuid4().hex[:6]
        self.run_dir = Path(runs_dir) / self.run_id
        self.store = ArtifactStore(self.run_dir / "artifacts")
        self.cache_dir = Path(cache_dir) if cache_dir else None
        self.llm = llm
        self.max_parallel = max_parallel
        self.records: dict[str, TaskRecord] = {}
        self.events: list[dict[str, Any]] = []

    # ---------------------------------------------------------------- helpers
    def _event(self, kind: str, task: str | None = None, **data: Any) -> None:
        evt = {"ts": round(time.time(), 3), "event": kind, "task": task, **data}
        self.events.append(evt)
        log.info("%s %s %s", kind, task or "", json.dumps(data, default=str) if data else "")

    def _family(self, task_id: str) -> list[str]:
        rec = self.records[task_id]
        out = [task_id]
        for child in rec.children:
            out.extend(self._family(child))
        return out

    def _settled(self, task_id: str) -> bool:
        return all(self.records[t].done for t in self._family(task_id))

    def _family_ok(self, task_id: str) -> bool:
        return all(self.records[t].ok for t in self._family(task_id))

    def _is_ancestor(self, maybe: str, task_id: str) -> bool:
        parent = self.records[task_id].parent
        while parent is not None:
            if parent == maybe:
                return True
            parent = self.records[parent].parent
        return False

    def _dep_state(self, task_id: str, dep: str) -> str:
        """'wait', 'ok' or 'failed' for one dependency of ``task_id``."""
        if self._is_ancestor(dep, task_id):  # a spawned task may read its own parent
            rec = self.records[dep]
            return "wait" if not rec.done else ("ok" if rec.ok else "failed")
        if not self._settled(dep):
            return "wait"
        return "ok" if self._family_ok(dep) else "failed"

    def _upstream(self, rec: TaskRecord) -> dict[str, list[tuple[str, Artifact]]]:
        found: dict[str, list[tuple[str, Artifact]]] = {}
        for dep in rec.spec.needs:
            family = [dep] if self._is_ancestor(dep, rec.spec.id) else self._family(dep)
            for tid in family:
                for name, art in self.records[tid].artifacts.items():
                    found.setdefault(name, []).append((tid, art))
        return found

    def _fingerprint(self, rec: TaskRecord, upstream: dict[str, list[tuple[str, Artifact]]]) -> str:
        agent_cls = self.registry[rec.spec.agent]
        payload = {
            "agent": rec.spec.agent,
            "version": agent_cls.version,
            "params": rec.spec.params,
            "inputs": sorted((n, a.sha256) for n, arts in upstream.items() for _, a in arts),
        }
        return hashlib.sha256(
            json.dumps(payload, sort_keys=True, default=str).encode()
        ).hexdigest()[:20]

    def _cache_load(self, fp: str) -> dict[str, Any] | None:
        if not self.cache_dir:
            return None
        meta = self.cache_dir / fp / "meta.json"
        if not meta.exists():
            return None
        data: dict[str, Any] = json.loads(meta.read_text())
        if not all(Path(a["path"]).exists() for a in data["artifacts"].values()):
            return None
        return data

    def _cache_save(self, fp: str, rec: TaskRecord) -> None:
        if not self.cache_dir:
            return
        folder = self.cache_dir / fp
        cache_store = ArtifactStore(folder)
        arts = {
            n: cache_store.import_artifact("files", a).to_dict() for n, a in rec.artifacts.items()
        }
        (folder / "meta.json").write_text(
            json.dumps(
                {
                    "artifacts": arts,
                    "metrics": rec.metrics,
                    "spawn": [s.__dict__ for s in rec.spawned],
                },
                default=str,
                indent=2,
            )
        )

    # ---------------------------------------------------------------- running
    def _add(self, spec: TaskSpec, parent: str | None = None) -> None:
        if spec.id in self.records:
            raise PipelineError(f"duplicate task id {spec.id!r}")
        if spec.agent not in self.registry:
            raise PipelineError(f"task {spec.id!r}: unknown agent {spec.agent!r}")
        for dep in spec.needs:
            if dep not in self.records:
                raise PipelineError(f"task {spec.id!r} needs unknown task {dep!r}")
        self.records[spec.id] = TaskRecord(spec, parent)
        if parent:
            self.records[parent].children.append(spec.id)

    async def _execute(self, rec: TaskRecord, settings: dict[str, Any], force: bool) -> None:
        upstream = self._upstream(rec)
        rec.inputs = {
            f"{tid}.{name}": a.sha256 for name, arts in upstream.items() for tid, a in arts
        }
        rec.fingerprint = self._fingerprint(rec, upstream)
        rec.status, rec.started = "running", time.time()

        cached = None if (force or not rec.spec.cache) else self._cache_load(rec.fingerprint)
        if cached is not None:
            for name, a in cached["artifacts"].items():
                rec.artifacts[name] = self.store.import_artifact(rec.spec.id, Artifact(**a))
            rec.metrics = cached.get("metrics", {})
            for s in cached.get("spawn", []):
                self._add(TaskSpec(**s), parent=rec.spec.id)
            rec.status, rec.finished = "cached", time.time()
            self._event("task_cached", rec.spec.id, fingerprint=rec.fingerprint)
            return

        inputs = Inputs({n: [a for _, a in arts] for n, arts in upstream.items()})
        agent = self.registry[rec.spec.agent](**rec.spec.params)
        ctx = AgentContext(
            self.run_id,
            rec.spec.id,
            settings,
            self.llm,
            logging.getLogger(f"datahound.{rec.spec.id}"),
        )
        for attempt in range(1, rec.spec.retries + 2):
            rec.attempts = attempt
            self._event("task_started", rec.spec.id, agent=rec.spec.agent, attempt=attempt)
            try:
                coro = agent.run(ctx, inputs)
                out: AgentOutput = await (
                    asyncio.wait_for(coro, rec.spec.timeout) if rec.spec.timeout else coro
                )
            except QualityGateError as exc:
                rec.status, rec.error = "failed", f"quality_gate: {exc}"
                break
            except Exception as exc:
                rec.error = f"{type(exc).__name__}: {exc}"
                self._event("task_error", rec.spec.id, attempt=attempt, error=rec.error)
                if attempt <= rec.spec.retries:
                    await asyncio.sleep(min(2 ** (attempt - 1), 10))
                    continue
                rec.status = "failed"
                break
            else:
                for name, data in out.artifacts.items():
                    rec.artifacts[name] = self.store.write(rec.spec.id, name, data)
                rec.metrics = out.metrics
                rec.error = None
                rec.status = "succeeded"
                rec.spawned = list(out.spawn)
                for spec in out.spawn:
                    self._add(spec, parent=rec.spec.id)
                    self._event("task_spawned", spec.id, parent=rec.spec.id, agent=spec.agent)
                self._cache_save(rec.fingerprint, rec)
                break
        rec.finished = time.time()
        self._event(
            "task_" + rec.status,
            rec.spec.id,
            seconds=round(rec.finished - (rec.started or rec.finished), 3),
            error=rec.error,
        )

    async def run(self, pipeline: Pipeline, force: bool = False) -> dict[str, Any]:
        pipeline.validate(self.registry)
        started = time.time()
        for spec in pipeline.tasks:
            self._add(spec)
        self._event("run_started", pipeline=pipeline.name, run_id=self.run_id)

        running: dict[str, asyncio.Task[None]] = {}
        while True:
            progressed = False
            for rec in list(self.records.values()):
                if rec.status != "pending" or rec.spec.id in running:
                    continue
                states = [self._dep_state(rec.spec.id, d) for d in rec.spec.needs]
                if "wait" in states:
                    continue
                if "failed" in states:
                    rec.status, rec.error = "skipped", "upstream failed"
                    self._event("task_skipped", rec.spec.id)
                    progressed = True
                    continue
                if len(running) >= self.max_parallel:
                    break
                running[rec.spec.id] = asyncio.create_task(
                    self._execute(rec, pipeline.settings, force)
                )
                progressed = True
            if not running:
                if all(r.done for r in self.records.values()):
                    break
                if not progressed:  # defensive: should be impossible for a valid DAG
                    for r in self.records.values():
                        if not r.done:
                            r.status, r.error = "failed", "unschedulable"
                    break
                continue
            done, _ = await asyncio.wait(running.values(), return_when=asyncio.FIRST_COMPLETED)
            for tid in [t for t, fut in running.items() if fut in done]:
                running.pop(tid).result()

        manifest = self._manifest(pipeline, started)
        self.run_dir.mkdir(parents=True, exist_ok=True)
        (self.run_dir / "manifest.json").write_text(json.dumps(manifest, indent=2, default=str))
        with (self.run_dir / "events.jsonl").open("w") as f:
            for e in self.events:
                f.write(json.dumps(e, default=str) + "\n")
        return manifest

    def _manifest(self, pipeline: Pipeline, started: float) -> dict[str, Any]:
        tasks = {}
        for tid, r in self.records.items():
            tasks[tid] = {
                "agent": r.spec.agent,
                "status": r.status,
                "attempts": r.attempts,
                "parent": r.parent,
                "needs": r.spec.needs,
                "fingerprint": r.fingerprint,
                "seconds": round((r.finished or 0) - (r.started or 0), 3) if r.started else 0,
                "error": r.error,
                "metrics": r.metrics,
                "inputs": r.inputs,
                "artifacts": {
                    n: {
                        "path": str(Path(a.path).relative_to(self.run_dir)),
                        "sha256": a.sha256,
                        "rows": a.rows,
                    }
                    for n, a in r.artifacts.items()
                },
            }
        statuses = [r.status for r in self.records.values()]
        return {
            "pipeline": pipeline.name,
            "run_id": self.run_id,
            "status": "succeeded"
            if all(s in ("succeeded", "cached") for s in statuses)
            else "failed",
            "started_at": datetime.fromtimestamp(started, UTC).isoformat(),
            "seconds": round(time.time() - started, 3),
            "counts": {s: statuses.count(s) for s in sorted(set(statuses))},
            "tasks": tasks,
        }

    def artifact(self, task_id: str, name: str) -> Any:
        return ArtifactStore.load(self.records[task_id].artifacts[name])
