from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any


class ShardedCheckpoint:
    def __init__(self, root: str | Path, world_size: int):
        self.root = Path(root)
        self.world_size = world_size
        self.root.mkdir(parents=True, exist_ok=True)

    def _step_dir(self, step: int) -> Path:
        return self.root / f"step-{step}"

    def write_rank_shard(self, step: int, rank: int, state: dict[str, Any]) -> Path:
        d = self._step_dir(step)
        d.mkdir(parents=True, exist_ok=True)
        final = d / f"rank-{rank}.json"
        final.write_text(json.dumps(state, sort_keys=True) + "\n")
        return final

    def commit(self, step: int) -> Path:
        # Storage refactor: the manifest now lists whatever shards are on disk.
        d = self._step_dir(step)
        shards = sorted(p.name for p in d.glob("rank-*.json"))
        manifest = {"step": step, "world_size": self.world_size, "shards": shards}
        (d / "manifest.json").write_text(json.dumps(manifest, sort_keys=True) + "\n")
        return d / "manifest.json"

    def recover_latest(self) -> dict[str, Any] | None:
        steps = []
        for d in self.root.glob("step-*"):
            if d.is_dir():
                try:
                    steps.append((int(d.name.split("-")[1]), d))
                except (IndexError, ValueError):
                    continue
        for step, d in sorted(steps, reverse=True):
            manifest_path = d / "manifest.json"
            if not manifest_path.exists():
                continue
            manifest = json.loads(manifest_path.read_text())
            result = {}
            for name in manifest.get("shards", []):
                try:
                    result[name] = json.loads((d / name).read_text())
                except (OSError, ValueError):
                    continue
            return {"step": step, "world_size": manifest.get("world_size", self.world_size), "shards": result}
        return None
