"""智能粗剪分析：场景切点、静音段、画面质量评分、高光候选片段、自动标签。"""
from __future__ import annotations

import re
import tempfile
from pathlib import Path

from .config import ffmpeg_exe
from .ffmpeg_utils import probe_media, run, run_bytes

FF = ffmpeg_exe()


def analyze_video(path: Path) -> dict:
    """分析视频：场景切点（scdet）、静音段（silencedetect）、评分与高光片段。"""
    info = probe_media(path)
    duration = float(info.get("duration") or 0.0)
    has_audio = bool(info.get("has_audio"))
    scenes: list[float] = []
    silences: list[tuple[float, float]] = []
    loudness_curve: list[float] = []

    # 1) 场景检测（scdet 在 info 级别逐帧输出采分；取局部突增的帧作为切点）
    r = run([FF, "-hide_banner", "-loglevel", "info", "-i", str(path),
             "-vf", "scdet=threshold=0:sc_pass=0", "-f", "null", "-"], timeout=900)
    scores: list[tuple[float, float]] = []
    for m in re.finditer(r"lavfi\.scd\.score:\s*([\d.]+),\s*lavfi\.scd\.time:\s*([\d.]+)", r.stderr):
        scores.append((float(m.group(2)), float(m.group(1))))
    cuts: list[float] = []
    last_cut = -10.0
    # 排除片头首帧（t≈0 的高分通常是 fade-in）
    filtered = [(t, sc) for t, sc in scores if t >= 0.35]
    for i, (t, sc) in enumerate(filtered):
        prev = filtered[i - 1][1] if i > 0 else 0.0
        nxt = filtered[i + 1][1] if i + 1 < len(filtered) else 0.0
        # 切点 = 该帧相对前后帧明显突增（局部峰值）
        threshold = max(1.2, prev * 1.8, nxt * 1.4)
        if sc >= threshold and sc >= 1.0 and t < duration - 0.3 and t - last_cut >= 0.4:
            cuts.append(round(t, 2))
            last_cut = t
    scenes = sorted(set(cuts))

    # 2) 静音检测
    if has_audio:
        r2 = run([FF, "-hide_banner", "-i", str(path), "-af",
                  "silencedetect=noise=-35dB:d=0.6", "-f", "null", "-"], timeout=600)
        starts = [float(x) for x in re.findall(r"silence_start:\s*(-?[\d.]+)", r2.stderr)]
        ends = [float(x) for x in re.findall(r"silence_end:\s*([\d.]+)", r2.stderr)]
        for i, s in enumerate(starts):
            e = ends[i] if i < len(ends) else duration
            if e - s >= 0.6:
                silences.append((max(0.0, s), min(duration, e)))

    # 3) 低采样音轨能量曲线（每 0.5s RMS），用于找高能量段
    loudness_curve = audio_energy_curve(path, duration) if has_audio else []

    # 4) 计算候选高光片段：基于场景切点/静音/能量分
    clips = build_highlight_clips(duration, scenes, silences, loudness_curve, has_audio)

    # 5) 画面质量评分（亮度/清晰度）
    quality = estimate_quality(path, duration)

    return {
        "duration": duration,
        "width": info.get("width", 0),
        "height": info.get("height", 0),
        "fps": info.get("fps", 0),
        "has_audio": has_audio,
        "scene_cuts": scenes,
        "silences": [{"start": round(s, 2), "end": round(e, 2)} for s, e in silences],
        "energy": loudness_curve,
        "highlights": clips,
        "quality": quality,
    }


def audio_energy_curve(path: Path, duration: float, step: float = 0.5) -> list[float]:
    """提取低采样率的音频 RMS 包络，返回 0~1 的列表。"""
    if duration <= 0 or step <= 0:
        return []
    sr = 8000
    try:
        rc, stdout, _ = run_bytes([FF, "-hide_banner", "-loglevel", "error", "-i", str(path),
                                   "-ac", "1", "-ar", str(sr), "-f", "s16le", "-"], timeout=300)
    except Exception:
        return []
    if rc != 0 or not stdout:
        return []
    import numpy as np
    usable = len(stdout) // 2 * 2
    if usable == 0:
        return []
    samples = np.frombuffer(stdout[:usable], dtype=np.int16).astype(np.float32)
    n = max(1, int(round(step * sr)))
    full_chunks = len(samples) // n
    rms_list: list[float] = []
    if full_chunks > 0:
        blocks = samples[: full_chunks * n].reshape(full_chunks, n)
        rms_arr = np.sqrt(np.mean(blocks * blocks, axis=1))
        rms_list.extend(np.minimum(1.0, rms_arr / 8000.0).tolist())
    rem = samples[full_chunks * n:]
    if len(rem) > 0:
        rms_rem = float(np.sqrt(np.mean(rem * rem)))
        rms_list.append(min(1.0, rms_rem / 8000.0))
    # 归一化
    mx = max(rms_list) if rms_list else 1.0
    if mx > 0:
        rms_list = [round(v / mx, 3) for v in rms_list]
    return rms_list


def build_highlight_clips(duration: float, scenes: list[float], silences: list[tuple[float, float]],
                          energy: list[float], has_audio: bool) -> list[dict]:
    """把素材切成可用的候选片段，按评分降序，返回 [{start,end,duration,score,type}]。"""
    if duration <= 0:
        return []
    # 候选边界 = 0, 场景切点, duration
    bounds = [0.0] + scenes + [duration]
    bounds = sorted(set(round(b, 2) for b in bounds))
    clips = []
    for i in range(len(bounds) - 1):
        s, e = bounds[i], bounds[i + 1]
        if e - s < 1.0:
            continue
        # 用静音段裁掉头尾静音
        ns, ne = s, e
        for (ss, se) in silences:
            if ss <= ns < se < ne:
                ns = se
            if ns < ss < ne <= se:
                ne = ss
        if ne - ns < 0.8:
            ns, ne = s, e
        dur = ne - ns
        score = 0.5
        # 由场景切点自然切出的独立镜头加分
        if s > 0.0 or e < duration:
            score += 0.08
        # 能量高说明有声音/情绪
        if has_audio and energy:
            a, b = int(ns / 0.5), max(int(ns / 0.5) + 1, int(ne / 0.5))
            seg = energy[a:b]
            if seg:
                score += sum(seg) / len(seg) * 0.3
        # 时长偏好 3~10 秒
        if 3 <= dur <= 10:
            score += 0.15
        elif dur > 20:
            score -= 0.1
        if not has_audio:
            score += 0.05
        clips.append({
            "start": round(ns, 2),
            "end": round(ne, 2),
            "duration": round(dur, 2),
            "score": round(min(1.0, max(0.0, score)), 3),
            "type": "highlight",
        })
    clips.sort(key=lambda c: -c["score"])
    return clips[:30]


def estimate_quality(path: Path, duration: float) -> dict:
    """用几张采样帧估算亮度/清晰度（拉普拉斯方差近似）。"""
    try:
        from PIL import Image, ImageFilter, ImageStat
        dims = []
        with tempfile.TemporaryDirectory() as td:
            tp = Path(td) / "f.jpg"
            for frac in (0.15, 0.5, 0.85):
                t = max(0.0, duration * frac)
                run([FF, "-hide_banner", "-loglevel", "error", "-y", "-ss", f"{t:.2f}",
                     "-i", str(path), "-frames:v", "1", "-vf", "scale=320:-2", str(tp)], timeout=60)
                if not (tp.exists() and tp.stat().st_size > 0):
                    continue
                try:
                    with Image.open(tp) as im:
                        g = im.convert("L")
                        brightness = ImageStat.Stat(g).mean[0]
                        sharp = ImageStat.Stat(g.filter(ImageFilter.FIND_EDGES)).stddev[0]
                        dims.append((brightness, sharp))
                except Exception:
                    pass
                tp.unlink(missing_ok=True)
        if not dims:
            return {"brightness": 0.5, "sharpness": 0.5, "score": 0.5}
        b = sum(d[0] for d in dims) / len(dims) / 255.0
        s = sum(d[1] for d in dims) / len(dims) / 80.0
        score = 0.5 * (1 - abs(b - 0.5) * 1.2) + 0.5 * min(1.0, s)
        return {"brightness": round(b, 3), "sharpness": round(min(1.0, s), 3),
                "score": round(min(1.0, max(0.0, score)), 3)}
    except Exception:
        return {"brightness": 0.5, "sharpness": 0.5, "score": 0.5}


def auto_tag_asset(asset) -> list[str]:
    """基于文件名 + 分析结果给出自动标签，供文案匹配。"""
    from pathlib import Path as _P
    name = _P(asset.name).stem.lower()
    tags: list[str] = []
    rules = {
        "风景": ["风景", "山水", "自然", "天空", "海", "山", "森林", "landscape", "nature", "sky"],
        "城市": ["城市", "街道", "楼", "city", "street", "urban"],
        "人物": ["人物", "人", "女孩", "男孩", "员工", "团队", "people", "person", "team"],
        "产品": ["产品", "手机", "电脑", "设备", "product", "device"],
        "科技": ["科技", "技术", "代码", "AI", "机器人", "tech", "code", "ai", "robot"],
        "美食": ["美食", "食物", "菜", "food", "meal"],
        "办公": ["办公", "会议", "白板", "office", "meeting"],
        "室内": ["室内", "房间", "家", "indoor", "room"],
        "特写": ["特写", "细节", "closeup", "detail"],
        "演示": ["演示", "录屏", "屏幕", "demo", "screen", "record"],
    }
    for tag, kws in rules.items():
        if any(k.lower() in name for k in kws):
            tags.append(tag)
    # 房产类标签（房间/户型识别，便于房产脚本匹配）
    from .realestate import ROOM_RULES
    for room, kws in ROOM_RULES:
        if any(k.lower() in name for k in kws):
            tags.append(room)
            if not getattr(asset, "room", None):
                asset.room = room
    a = asset.analysis or {}
    if a.get("quality", {}).get("score", 0.5) >= 0.6:
        tags.append("高清")
    if asset.kind == "image":
        tags.append("图片")
    if asset.kind == "audio":
        tags.append("音频")
    if asset.duration > 20:
        tags.append("长素材")
    vm_tags = (getattr(asset, "vision_meta", None) or {}).get("tags") or []
    for vt in vm_tags:
        if vt and vt not in tags:
            tags.append(vt)
    return list(dict.fromkeys(tags))
