"""AI 听感诊断与一键修音引擎：基于频谱与底噪分析自动诊断录音问题，并提供 5 档专业人声修音预设。"""
from __future__ import annotations

from pathlib import Path

import numpy as np

from .config import ffmpeg_exe
from .ffmpeg_utils import run_bytes

FF = ffmpeg_exe()

VOICE_ENHANCE_PRESETS: dict[str, dict] = {
    "studio": {
        "id": "studio",
        "name": "棚录近麦（默认推荐）",
        "desc": "高通去低频隆隆声 + 温和压缩，人声紧贴镜头",
        "filter": "highpass=f=75,acompressor=threshold=-18dB:ratio=2.5:attack=10:release=120:makeup=2dB",
    },
    "clarity": {
        "id": "clarity",
        "name": "去闷增清晰（酒店/会议室救音）",
        "desc": "衰减 280Hz 浑浊闷感 + 轻度降噪 + 提升 3.2kHz 人声清晰度",
        "filter": (
            "highpass=f=95,afftdn=nf=-25,"
            "equalizer=f=280:t=q:w=1.2:g=-3.5,"
            "equalizer=f=3200:t=q:w=1.4:g=4.0,"
            "equalizer=f=7500:t=q:w=1.0:g=1.8,"
            "acompressor=threshold=-18dB:ratio=3.0:attack=8:release=100:makeup=2.5dB"
        ),
    },
    "denoise": {
        "id": "denoise",
        "name": "强力降噪（空调/户外底噪）",
        "desc": "自适应频域降噪 + 人声聚焦压缩，消除环境持续噪声",
        "filter": (
            "highpass=f=90,afftdn=nf=-20:tn=1,"
            "equalizer=f=2600:t=q:w=1.3:g=2.2,"
            "acompressor=threshold=-20dB:ratio=2.8:attack=10:release=140:makeup=2dB"
        ),
    },
    "warm": {
        "id": "warm",
        "name": "播客磁性温暖（Vlog/情感叙事）",
        "desc": "轻微增强 180Hz 胸腔厚度，听感温暖柔和耐听",
        "filter": (
            "highpass=f=65,"
            "equalizer=f=180:t=q:w=1.1:g=2.5,"
            "equalizer=f=2800:t=q:w=1.5:g=1.6,"
            "acompressor=threshold=-17dB:ratio=2.4:attack=12:release=140:makeup=2dB"
        ),
    },
    "raw": {
        "id": "raw",
        "name": "原始人声（不修饰）",
        "desc": "保留原始录音质感，仅做标准响度归一化",
        "filter": "anull",
    },
}


def list_voice_presets() -> list[dict]:
    return [
        {"id": v["id"], "name": v["name"], "desc": v["desc"]}
        for v in VOICE_ENHANCE_PRESETS.values()
    ]


def build_voice_filter_chain(preset: str | None) -> str:
    key = (preset or "studio").strip().lower()
    cfg = VOICE_ENHANCE_PRESETS.get(key) or VOICE_ENHANCE_PRESETS["studio"]
    return cfg["filter"]


def diagnose_audio(audio_path: Path) -> dict:
    """对音频进行听感频谱诊断：检测底噪过高、人声发闷/距离感、响度偏弱，给出推荐修音预设。"""
    default_res = {
        "ok": False,
        "rms_db": -24.0,
        "noise_floor_db": -50.0,
        "clarity_ratio": 0.5,
        "recommended_preset": "studio",
        "issues": [],
        "summary": "音频均衡，建议使用默认「棚录近麦」修音。",
    }
    if not audio_path or not audio_path.exists():
        return default_res

    sr = 16000
    rc, stdout, _ = run_bytes([
        FF, "-hide_banner", "-loglevel", "error",
        "-t", "20", "-i", str(audio_path),
        "-ac", "1", "-ar", str(sr), "-f", "s16le", "-",
    ], timeout=30)
    usable = (len(stdout) // 2) * 2 if stdout else 0
    if rc != 0 or usable < 3200:
        return default_res

    samples = np.frombuffer(stdout[:usable], dtype=np.int16).astype(np.float32) / 32768.0
    rms = float(np.sqrt(np.mean(samples * samples)))
    rms_db = round(20.0 * float(np.log10(max(rms, 1e-6))), 1)

    # 100ms 帧能量分布：低 15% 分位近似背景底噪
    hop = 1600
    nf = len(samples) // hop
    if nf >= 4:
        frames = samples[: nf * hop].reshape(nf, hop)
        f_rms = np.sqrt(np.mean(frames * frames, axis=1))
        noise_floor = float(np.percentile(f_rms, 15.0))
        noise_floor_db = round(20.0 * float(np.log10(max(noise_floor, 1e-6))), 1)
    else:
        noise_floor_db = -55.0

    # 频谱明亮度：2000~5500Hz 清晰度频段 vs 150~600Hz 闷感频段
    n_fft = min(len(samples), 32768)
    win = np.hanning(n_fft).astype(np.float32)
    spec = np.abs(np.fft.rfft(samples[:n_fft] * win))
    freqs = np.fft.rfftfreq(n_fft, d=1.0 / sr)
    mud = float(np.sqrt(np.mean(spec[(freqs >= 150) & (freqs <= 600)] ** 2))) + 1e-6
    pres = float(np.sqrt(np.mean(spec[(freqs >= 2000) & (freqs <= 5500)] ** 2)))
    clarity_ratio = round(min(2.0, pres / mud), 3)

    issues: list[str] = []
    rec = "studio"
    if noise_floor_db > -36.0 and (rms_db - noise_floor_db) < 16.0 and (rms_db - noise_floor_db) > 1.5:
        issues.append(f"环境底噪偏高（约 {noise_floor_db} dB）")
        rec = "denoise"
    if clarity_ratio < 0.22:
        issues.append("高频清晰度偏低（听感略闷或有房间距离感）")
        rec = "clarity"
    if rms_db < -28.0:
        issues.append(f"整体人声偏轻（RMS {rms_db} dB）")

    if not issues:
        summary = f"人声频谱均衡（RMS {rms_db} dB，底噪 {noise_floor_db} dB），推荐使用「棚录近麦」。"
    else:
        rec_name = VOICE_ENHANCE_PRESETS[rec]["name"]
        summary = f"检测到：{'、'.join(issues)}；已自动推荐「{rec_name}」。"

    return {
        "ok": True,
        "rms_db": rms_db,
        "noise_floor_db": noise_floor_db,
        "clarity_ratio": clarity_ratio,
        "recommended_preset": rec,
        "issues": issues,
        "summary": summary,
    }
