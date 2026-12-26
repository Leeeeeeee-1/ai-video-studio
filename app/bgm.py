"""内置 BGM 库：曲目来自 MoneyPrinterTurbo（MIT），支持按文件名/随机选曲。"""
from __future__ import annotations

import random
from pathlib import Path

from .config import BASE_DIR

BGM_DIR = BASE_DIR / "app" / "resources" / "bgm"


def list_tracks() -> list[dict]:
    """返回内置曲目 [{name, path, size}]。"""
    out = []
    if BGM_DIR.exists():
        for f in sorted(BGM_DIR.glob("*.mp3")):
            out.append({"name": f.name, "size": f.stat().st_size,
                        "url": f"/api/bgm/{f.name}"})
    return out


def resolve_track(track: str | None = None, rng: random.Random | None = None) -> Path | None:
    """根据曲名解析内置曲目；空或 random 时随机选一首。"""
    if not BGM_DIR.exists():
        return None
    files = sorted(BGM_DIR.glob("*.mp3"))
    if not files:
        return None
    if track and track not in ("random", "auto"):
        p = BGM_DIR / Path(track).name
        if p.exists():
            return p
    return (rng or random).choice(files)
