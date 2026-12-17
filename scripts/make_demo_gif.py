"""Render a run's real event log as an animated terminal GIF (docs/demo.gif).

Usage: python scripts/make_demo_gif.py reports/latest docs/demo.gif

Every line in the GIF comes from events.jsonl and manifest.json of an actual run; nothing
is typed by hand.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

W, H, PAD, LINE = 980, 560, 18, 19
BG, FG, DIM = (24, 26, 33), (220, 223, 228), (120, 126, 140)
COLORS = {
    "ok": (99, 199, 120),
    "run": (97, 175, 239),
    "warn": (229, 192, 123),
    "bad": (224, 108, 117),
}


def font(size: int = 14) -> ImageFont.ImageFont | ImageFont.FreeTypeFont:
    for name in ("DejaVuSansMono.ttf", "/usr/share/fonts/truetype/dejavu/DejaVuSansMono.ttf"):
        try:
            return ImageFont.truetype(name, size)
        except OSError:
            continue
    return ImageFont.load_default()


def short(metrics: dict, keys: int = 3) -> str:
    items = [
        (k, v)
        for k, v in metrics.items()
        if isinstance(v, int | float | str) and not isinstance(v, bool)
    ]
    return ", ".join(f"{k}={v}" for k, v in items[:keys])


def lines_from(run_dir: Path) -> list[tuple[str, tuple[int, int, int]]]:
    manifest = json.loads((run_dir / "manifest.json").read_text())
    events = [json.loads(x) for x in (run_dir / "events.jsonl").read_text().splitlines()]
    t0 = events[0]["ts"]
    out = [("$ datahound run pipelines/payments_radar.yaml --publish reports/latest", FG)]
    for e in events:
        t = f"[{e['ts'] - t0:7.1f}s]"
        kind, task = e["event"], e.get("task") or ""
        if kind == "task_started" and e.get("attempt", 1) == 1:
            out.append((f"{t} > {task:<26} {e.get('agent', '')}", COLORS["run"]))
        elif kind == "task_spawned":
            out.append((f"{t} + {task:<26} spawned by {e.get('parent')}", COLORS["warn"]))
        elif kind == "task_error":
            out.append((f"{t} ! {task:<26} retry after {e.get('error', '')[:40]}", COLORS["warn"]))
        elif kind in ("task_succeeded", "task_cached"):
            m = manifest["tasks"].get(task, {}).get("metrics", {})
            word = "cached" if kind == "task_cached" else f"{e.get('seconds', 0):.1f}s"
            out.append((f"{t} v {task:<26} {word:>7}  {short(m)}", COLORS["ok"]))
        elif kind in ("task_failed", "task_skipped"):
            out.append((f"{t} x {task:<26} {kind[5:]} {e.get('error') or ''}"[:118], COLORS["bad"]))
    status = manifest["status"]
    out.append(
        (
            f"run {status} in {manifest['seconds']:.0f}s: "
            + ", ".join(f"{k} {v}" for k, v in manifest["counts"].items()),
            COLORS["ok"] if status == "succeeded" else COLORS["bad"],
        )
    )
    return out


def render(lines: list[tuple[str, tuple[int, int, int]]], dest: Path) -> None:
    f = font()
    rows = (H - 2 * PAD - 28) // LINE
    frames = []
    for n in range(1, len(lines) + 1):
        img = Image.new("RGB", (W, H), BG)
        d = ImageDraw.Draw(img)
        for i, c in enumerate(((255, 95, 86), (255, 189, 46), (39, 201, 63))):
            d.ellipse((PAD + i * 20, PAD, PAD + 12 + i * 20, PAD + 12), fill=c)
        d.text((W // 2 - 90, PAD - 2), "DataHound live run", fill=DIM, font=f)
        shown = lines[max(0, n - rows) : n]
        for i, (text, color) in enumerate(shown):
            d.text((PAD, PAD + 28 + i * LINE), text[:118], fill=color, font=f)
        frames.append(img)
    durations = [350] * (len(frames) - 1) + [4000]
    dest.parent.mkdir(parents=True, exist_ok=True)
    frames[0].save(
        dest, save_all=True, append_images=frames[1:], duration=durations, loop=0, optimize=True
    )


if __name__ == "__main__":
    src = Path(sys.argv[1] if len(sys.argv) > 1 else "reports/latest")
    out = Path(sys.argv[2] if len(sys.argv) > 2 else "docs/demo.gif")
    render(lines_from(src), out)
    print(f"wrote {out}")
