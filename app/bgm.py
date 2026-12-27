"""内置 BGM 库：曲目来自 MoneyPrinterTurbo（MIT），支持声学节拍/能量分析、场景与剪辑节奏智能匹配及随机选曲。"""
from __future__ import annotations

import random
from pathlib import Path

import numpy as np

from .config import BASE_DIR, ffmpeg_exe
from .ffmpeg_utils import run_bytes

BGM_DIR = BASE_DIR / "app" / "resources" / "bgm"

# 按场景分配确定性的内置配乐基准索引，使「自动配乐(auto)」区别于「随机配乐(random)」
_SCENE_TRACK_INDEX = {
    "realestate": 0,
    "vlog": 1,
    "tech": 2,
    "social": 3,
}

_PROFILE_CACHE: dict[tuple[str, int], dict] = {}


def analyze_track_profile(path: Path) -> dict:
    """对音频曲目进行轻量级声学特征分析（能量 RMS、节拍瞬态密度、高频明亮度、情绪标签），结果按 mtime 缓存。"""
    try:
        st = path.stat()
    except OSError:
        return {"energy": 0.5, "tempo_density": 0.5, "brightness": 0.5, "mood": "warm"}
    key = (str(path.resolve()), st.st_mtime_ns)
    cached = _PROFILE_CACHE.get(key)
    if cached is not None:
        return cached

    profile = {"energy": 0.5, "tempo_density": 0.5, "brightness": 0.5, "mood": "warm"}
    try:
        rc, stdout, _ = run_bytes([
            ffmpeg_exe(), "-hide_banner", "-loglevel", "error",
            "-t", "12", "-i", str(path),
            "-ac", "1", "-ar", "16000", "-f", "s16le", "-",
        ], timeout=20)
        usable = (len(stdout) // 2) * 2 if stdout else 0
        if rc == 0 and usable > 3200:
            samples = np.frombuffer(stdout[:usable], dtype=np.int16).astype(np.float32) / 32768.0
            rms = float(np.sqrt(np.mean(samples * samples)))
            energy = round(min(1.0, rms / 0.22), 3)

            # 50ms 帧能量差分（Onset Flux）估计节拍活跃密度
            hop = 800  # 50ms @ 16kHz
            n_frames = len(samples) // hop
            if n_frames > 8:
                frames = samples[: n_frames * hop].reshape(n_frames, hop)
                frame_rms = np.sqrt(np.mean(frames * frames, axis=1))
                flux = np.maximum(0.0, np.diff(frame_rms))
                thresh = float(np.mean(flux) + 0.85 * np.std(flux)) + 1e-5
                peaks_per_sec = float(np.sum(flux > thresh)) / (n_frames * 0.05)
                tempo_density = round(max(0.05, min(1.0, peaks_per_sec / 4.5)), 3)
            else:
                tempo_density = 0.5

            # 过零率估计高频明亮度
            zcr = float(np.mean(np.abs(np.diff(np.signbit(samples)))))
            brightness = round(max(0.05, min(1.0, zcr / 0.18)), 3)

            if tempo_density >= 0.62 and energy >= 0.52:
                mood = "upbeat"
            elif brightness >= 0.52:
                mood = "tech"
            elif energy <= 0.38:
                mood = "calm"
            else:
                mood = "warm"
            profile = {
                "energy": energy,
                "tempo_density": tempo_density,
                "brightness": brightness,
                "mood": mood,
            }
    except Exception:
        pass

    _PROFILE_CACHE[key] = profile
    return profile


def list_tracks(with_profile: bool = False) -> list[dict]:
    """返回内置曲目 [{name, size, url, ...}]。"""
    out = []
    if BGM_DIR.exists():
        for f in sorted(BGM_DIR.glob("*.mp3")):
            item = {
                "name": f.name,
                "size": f.stat().st_size,
                "url": f"/api/bgm/{f.name}",
            }
            if with_profile:
                item["profile"] = analyze_track_profile(f)
            out.append(item)
    return out


def resolve_track_detail(
    track: str | None = None,
    rng: random.Random | None = None,
    scene: str = "",
    avg_shot_sec: float = 0.0,
    variant: int | None = None,
) -> dict | None:
    """解析配乐并返回曲目路径、声学特征与匹配原因。"""
    if not BGM_DIR.exists():
        return None
    files = sorted(BGM_DIR.glob("*.mp3"))
    if not files:
        return None

    # 1) 显式指定曲目名
    if track and track not in ("random", "auto"):
        p = BGM_DIR / Path(track).name
        if p.exists():
            prof = analyze_track_profile(p)
            return {"path": p, "name": p.name, "url": f"/api/bgm/{p.name}", **prof, "reason": "指定曲目"}

    # 2) 批量混剪变体不撞曲轮换
    if variant is not None and track in (None, "", "random", "auto"):
        scene_key = (scene or "").strip().lower()
        base_idx = _SCENE_TRACK_INDEX.get(scene_key, 0)
        p = files[(base_idx + int(variant)) % len(files)]
        prof = analyze_track_profile(p)
        return {"path": p, "name": p.name, "url": f"/api/bgm/{p.name}", **prof, "reason": f"混剪变体 V{variant + 1} 独立配乐"}

    # 3) 智能自动配乐（auto）：结合场景风格与镜头剪辑节奏（avg_shot_sec）确定性匹配
    if track == "auto":
        scene_key = (scene or "").strip().lower()
        if scene_key in _SCENE_TRACK_INDEX and avg_shot_sec <= 0.0:
            p = files[_SCENE_TRACK_INDEX[scene_key] % len(files)]
            prof = analyze_track_profile(p)
            return {
                "path": p,
                "name": p.name,
                "url": f"/api/bgm/{p.name}",
                **prof,
                "reason": f"按场景「{scene_key}」情绪匹配（{prof['mood']}）",
            }
        if avg_shot_sec > 0.0:
            # 快切(<2.2s) 期望高节拍密度；舒缓长镜(>3.6s) 期望低节拍密度
            target_tempo = max(0.15, min(0.92, 2.1 / max(0.8, float(avg_shot_sec))))
            pref_idx = _SCENE_TRACK_INDEX.get(scene_key, -1)
            best_p = files[0]
            best_score = -1e9
            for idx_f, f in enumerate(files):
                prof = analyze_track_profile(f)
                tempo_fit = 1.0 - abs(float(prof["tempo_density"]) - target_tempo)
                scene_bonus = 0.38 if idx_f == (pref_idx % len(files)) and pref_idx >= 0 else 0.0
                score = tempo_fit + scene_bonus
                if score > best_score:
                    best_score = score
                    best_p = f
            prof = analyze_track_profile(best_p)
            return {
                "path": best_p,
                "name": best_p.name,
                "url": f"/api/bgm/{best_p.name}",
                **prof,
                "reason": f"按剪辑节奏({avg_shot_sec:.1f}s/镜)与声学节拍密度({prof['tempo_density']})智能匹配",
            }
        p = files[0]
        prof = analyze_track_profile(p)
        return {"path": p, "name": p.name, "url": f"/api/bgm/{p.name}", **prof, "reason": "默认智能配乐"}

    # 4) 随机配乐（random）
    p = (rng or random).choice(files)
    prof = analyze_track_profile(p)
    return {"path": p, "name": p.name, "url": f"/api/bgm/{p.name}", **prof, "reason": "随机选曲"}


def resolve_track(
    track: str | None = None,
    rng: random.Random | None = None,
    scene: str = "",
    avg_shot_sec: float = 0.0,
    variant: int | None = None,
) -> Path | None:
    """根据曲名、场景与镜头节奏解析内置曲目路径。"""
    detail = resolve_track_detail(track=track, rng=rng, scene=scene, avg_shot_sec=avg_shot_sec, variant=variant)
    return detail["path"] if detail else None
