"""Command line: ``datahound run``, ``datahound agents``, ``datahound bench``."""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import shutil
import sys
from pathlib import Path
from typing import Any

from .agents import REGISTRY
from .core import Orchestrator, Pipeline
from .llm import llm_from_env


def run_summary(manifest: dict[str, Any]) -> str:
    lines = [
        f"# Run {manifest['run_id']}",
        "",
        f"Pipeline `{manifest['pipeline']}`: **{manifest['status']}** in "
        f"{manifest['seconds']:.1f}s. Task counts: "
        + ", ".join(f"{k} {v}" for k, v in manifest["counts"].items()),
        "",
        "| Task | Agent | Status | Attempts | Seconds | Parent | Key metrics |",
        "|---|---|---|---:|---:|---|---|",
    ]
    for tid, t in manifest["tasks"].items():
        metrics = {
            k: v
            for k, v in t["metrics"].items()
            if isinstance(v, int | float | str) and not isinstance(v, bool)
        }
        shown = ", ".join(f"{k}={v}" for k, v in list(metrics.items())[:5])
        lines.append(
            f"| {tid} | {t['agent']} | {t['status']} | {t['attempts']} | "
            f"{t['seconds']:.1f} | {t['parent'] or ''} | {shown} |"
        )
    errors = [(tid, t["error"]) for tid, t in manifest["tasks"].items() if t["error"]]
    if errors:
        lines += ["", "## Errors", ""] + [f"- `{tid}`: {e}" for tid, e in errors]
    return "\n".join(lines) + "\n"


def publish(orch: Orchestrator, manifest: dict[str, Any], dest: Path) -> None:
    dest.mkdir(parents=True, exist_ok=True)
    for tid in ("report", "critic"):
        rec = orch.records.get(tid)
        if rec is None:
            continue
        for art in rec.artifacts.values():
            shutil.copyfile(art.path, dest / Path(art.path).name)
    shutil.copyfile(orch.run_dir / "manifest.json", dest / "manifest.json")
    shutil.copyfile(orch.run_dir / "events.jsonl", dest / "events.jsonl")
    (dest / "RUN.md").write_text(run_summary(manifest))


def cmd_run(args: argparse.Namespace) -> int:
    pipeline = Pipeline.from_yaml(args.pipeline)
    orch = Orchestrator(
        REGISTRY,
        runs_dir=args.runs_dir,
        cache_dir=None if args.no_cache else args.cache_dir,
        llm=llm_from_env(),
        max_parallel=args.max_parallel,
    )
    manifest = asyncio.run(orch.run(pipeline, force=args.force))
    print(run_summary(manifest))
    if args.publish:
        publish(orch, manifest, Path(args.publish))
        print(f"published to {args.publish}")
    return 0 if manifest["status"] == "succeeded" else 1


def cmd_agents(args: argparse.Namespace) -> int:
    for name, cls in sorted(REGISTRY.items()):
        doc = (cls.__doc__ or "").strip().splitlines()
        print(f"{name:22} v{cls.version}  {doc[0] if doc else ''}")
    return 0


def cmd_bench(args: argparse.Namespace) -> int:
    from . import bench

    results = asyncio.run(bench.run(args.which))
    text = json.dumps(results, indent=2)
    print(text)
    if args.out:
        Path(args.out).parent.mkdir(parents=True, exist_ok=True)
        Path(args.out).write_text(text + "\n")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="datahound", description=__doc__)
    parser.add_argument("-v", "--verbose", action="store_true")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("run", help="run a pipeline")
    p.add_argument("pipeline")
    p.add_argument("--publish", help="copy the report and manifest to this folder")
    p.add_argument("--force", action="store_true", help="ignore the task cache")
    p.add_argument("--no-cache", action="store_true")
    p.add_argument("--runs-dir", default="runs")
    p.add_argument("--cache-dir", default=".cache/tasks")
    p.add_argument("--max-parallel", type=int, default=4)
    p.set_defaults(fn=cmd_run)

    p = sub.add_parser("agents", help="list the registered agents")
    p.set_defaults(fn=cmd_agents)

    p = sub.add_parser("bench", help="run the offline benchmarks")
    p.add_argument(
        "which",
        nargs="?",
        default="all",
        choices=["all", "crawler", "spikes", "critic", "orchestrator"],
    )
    p.add_argument("--out")
    p.set_defaults(fn=cmd_bench)

    args = parser.parse_args(argv)
    logging.basicConfig(
        level=logging.INFO if args.verbose else logging.WARNING,
        format="%(asctime)s %(name)s %(message)s",
        stream=sys.stderr,
    )
    return int(args.fn(args))


if __name__ == "__main__":
    raise SystemExit(main())
