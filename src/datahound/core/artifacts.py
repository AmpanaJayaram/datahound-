"""Artifacts: every value an agent produces is written to disk with a content hash.

Hashes give the orchestrator lineage (which input produced which output) and let it
skip a task whose inputs and parameters have not changed since the last run.
"""

from __future__ import annotations

import hashlib
import json
import shutil
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

Table = list[dict[str, Any]]


@dataclass(frozen=True)
class Artifact:
    name: str
    kind: str  # table | json | text | binary
    path: str
    sha256: str
    rows: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _sha(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 16), b""):
            h.update(chunk)
    return h.hexdigest()


def _default(o: Any) -> Any:
    if hasattr(o, "isoformat"):
        return o.isoformat()
    if hasattr(o, "item"):  # numpy scalars
        return o.item()
    raise TypeError(f"not JSON serialisable: {type(o).__name__}")


class ArtifactStore:
    def __init__(self, root: str | Path) -> None:
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)

    def write(self, task_id: str, name: str, data: Any) -> Artifact:
        folder = self.root / task_id
        folder.mkdir(parents=True, exist_ok=True)
        if isinstance(data, bytes):  # e.g. a chart; the name carries the extension
            path, kind, rows = folder / name, "binary", None
            path.write_bytes(data)
        elif isinstance(data, str):
            path, kind, rows = folder / f"{name}.md", "text", None
            path.write_text(data, encoding="utf-8")
        elif isinstance(data, list):
            path, kind, rows = folder / f"{name}.jsonl", "table", len(data)
            with path.open("w", encoding="utf-8") as f:
                for row in data:
                    f.write(json.dumps(row, default=_default, sort_keys=True) + "\n")
        else:
            path, kind, rows = folder / f"{name}.json", "json", None
            path.write_text(
                json.dumps(data, default=_default, indent=2, sort_keys=True), encoding="utf-8"
            )
        return Artifact(name, kind, str(path), _sha(path), rows)

    @staticmethod
    def load(artifact: Artifact) -> Any:
        path = Path(artifact.path)
        if artifact.kind == "binary":
            return path.read_bytes()
        if artifact.kind == "text":
            return path.read_text(encoding="utf-8")
        if artifact.kind == "table":
            with path.open(encoding="utf-8") as f:
                return [json.loads(line) for line in f if line.strip()]
        return json.loads(path.read_text(encoding="utf-8"))

    def import_artifact(self, task_id: str, artifact: Artifact) -> Artifact:
        """Copy a cached artifact into this run's folder."""
        folder = self.root / task_id
        folder.mkdir(parents=True, exist_ok=True)
        dest = folder / Path(artifact.path).name
        shutil.copyfile(artifact.path, dest)
        return Artifact(artifact.name, artifact.kind, str(dest), artifact.sha256, artifact.rows)
