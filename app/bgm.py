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


# 按场景分配确定性的内置配乐索引，使「自动配乐(auto)」区别于「随机配乐(random)」
_SCENE_TRACK_INDEX = {
    "realestate": 0,
    "vlog": 1,
    "tech": 2,
    "social": 3,
}


def resolve_track(track: str | None = None, rng: random.Random | None = None,
                  scene: str = "") -> Path | None:
    """根据曲名解析内置曲目：
    - 具体曲名：返回对应文件
    - 'auto'：按场景确定性挑选匹配曲目（保证同场景风格一致，区别于 random）
    - 'random' / 空：随机选一首
    """
    if not BGM_DIR.exists():
        return None
    files = sorted(BGM_DIR.glob("*.mp3"))
    if not files:
        return None
    if track and track not in ("random", "auto"):
        p = BGM_DIR / Path(track).name
        if p.exists():
            return p
    if track == "auto":
        idx = _SCENE_TRACK_INDEX.get((scene or "").strip().lower(), 0)
        return files[idx % len(files)]
    return (rng or random).choice(files)
