"""一键复刻参考视频引擎：上传参考视频 → 拆解画幅/镜头切点/真实运镜方向/节奏/能量/色调/口播 → 双模式精准复刻到自有素材。

支持两种复刻节奏模式（timing_mode）：
- strict_rhythm（严格节奏复刻，默认）：按原片每镜时长反推字数预算 + 渲染期自适应无变调倍速拟合，切点误差 ≤ 2 帧
- voice_complete（口播完整优先）：不压缩不截断长口播，允许镜头随实际配音顺延
"""
from __future__ import annotations

import logging
import math
import re
from pathlib import Path

import numpy as np
from PIL import Image, ImageStat

from . import analyzer, presets, providers, script_gen, store
from .config import ffmpeg_exe, load_settings
from .ffmpeg_utils import probe_media, run

logger = logging.getLogger("video_studio")
FF = ffmpeg_exe()
VALID_TIMING_MODES = ("strict_rhythm", "voice_complete")


def reference_dir(pid: str) -> Path:
    d = store.project_dir(pid) / "reference"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _classify_aspect(w: int, h: int) -> tuple[str, str]:
    if w <= 0 or h <= 0:
        return "16:9", "horizontal"
    ratio = w / h
    if ratio < 0.8:
        return "9:16", "vertical"
    if ratio <= 1.25:
        return "1:1", "square"
    return "16:9", "horizontal"


def _extract_shot_thumb(video_path: Path, ts: float, dst: Path, scale_w: int = 480) -> bool:
    dst.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        FF, "-hide_banner", "-loglevel", "error", "-y",
        "-ss", f"{max(0.0, ts):.3f}", "-i", str(video_path),
        "-frames:v", "1", "-vf", f"scale='min({scale_w},iw)':-2", "-q:v", "3", str(dst),
    ]
    r = run(cmd, timeout=60)
    return r.returncode == 0 and dst.exists() and dst.stat().st_size > 0


def _to_gray_128(frame: Image.Image | np.ndarray, sz: int = 128) -> np.ndarray:
    if isinstance(frame, np.ndarray):
        arr = frame
        if arr.ndim == 3:
            arr = arr[..., :3].mean(axis=2)
        im = Image.fromarray(np.clip(arr, 0, 255).astype(np.uint8), mode="L")
    else:
        im = frame.convert("L")
    if im.size != (sz, sz):
        im = im.resize((sz, sz), Image.BILINEAR)
    return np.asarray(im, dtype=np.float32)


def detect_shot_motion(
    frame_a: Image.Image | np.ndarray,
    frame_b: Image.Image | np.ndarray,
    fallback: str = "kenburns",
) -> str:
    """基于镜头首尾两帧的多尺度归一化互相关（NCC）反推原片真实运镜方向：
    返回 'zoom_in' | 'zoom_out' | 'kenburns' | 'none'。
    """
    sz = 128
    ga = _to_gray_128(frame_a, sz)
    gb = _to_gray_128(frame_b, sz)

    # 纯色或极低纹理画面无法做光流匹配，回退角色启发式
    if float(ga.std()) < 1.8 or float(gb.std()) < 1.8:
        return fallback

    # 帧间像素平均绝对差极小 → 固定机位静止镜头
    mad = float(np.mean(np.abs(ga - gb)))
    if mad < 1.8:
        return "none"

    hw = 32  # 取 frame_a 中心 64x64 纹理块
    c = sz // 2
    patch_a = ga[c - hw:c + hw, c - hw:c + hw]
    pa_std = float(patch_a.std())
    if pa_std < 1.5:
        return fallback
    pa_norm = (patch_a - float(patch_a.mean())) / pa_std

    best_ncc = -1.0
    best_scale = 1.0
    best_shift = 0
    gb_pil = Image.fromarray(np.clip(gb, 0, 255).astype(np.uint8), mode="L")

    for scale in (0.80, 0.87, 0.93, 1.0, 1.08, 1.16, 1.24):
        shw = int(round(hw * scale))
        shifts = (0, -8, 8, -14, 14) if abs(scale - 1.0) < 0.09 else (0, -6, 6)
        for dx in shifts:
            for dy in shifts:
                x0, x1 = c + dx - shw, c + dx + shw
                y0, y1 = c + dy - shw, c + dy + shw
                if x0 < 0 or y0 < 0 or x1 > sz or y1 > sz or (x1 - x0) < 16:
                    continue
                crop_b = gb_pil.crop((x0, y0, x1, y1)).resize((hw * 2, hw * 2), Image.BILINEAR)
                cb = np.asarray(crop_b, dtype=np.float32)
                cb_std = float(cb.std())
                if cb_std < 1.2:
                    continue
                ncc = float(np.mean(pa_norm * ((cb - float(cb.mean())) / cb_std)))
                if ncc > best_ncc:
                    best_ncc = ncc
                    best_scale = scale
                    best_shift = abs(dx) + abs(dy)

    if best_ncc < 0.35:
        return fallback
    if best_scale >= 1.07:
        return "zoom_in"
    if best_scale <= 0.93:
        return "zoom_out"
    if best_shift >= 6:
        return "kenburns"
    return "none"


def _detect_shot_motion_from_video(video_path: Path, st: float, dur: float,
                                   work_dir: Path, idx: int, fallback: str) -> str:
    if dur < 0.7:
        return fallback
    fa = work_dir / f"_mot_{idx}_a.jpg"
    fb = work_dir / f"_mot_{idx}_b.jpg"
    try:
        ok_a = _extract_shot_thumb(video_path, st + dur * 0.16, fa, scale_w=160)
        ok_b = _extract_shot_thumb(video_path, st + dur * 0.84, fb, scale_w=160)
        if ok_a and ok_b:
            with Image.open(fa) as ima, Image.open(fb) as imb:
                return detect_shot_motion(ima, imb, fallback=fallback)
    except Exception:
        pass
    finally:
        fa.unlink(missing_ok=True)
        fb.unlink(missing_ok=True)
    return fallback


def _image_tone_stats(img_path: Path) -> tuple[float, float]:
    """返回 (亮度 0~1, 暖色倾向 -1~1)。"""
    try:
        with Image.open(img_path) as im:
            rgb = im.convert("RGB").resize((64, 64))
            r, g, b = ImageStat.Stat(rgb).mean
            luma = (0.299 * r + 0.587 * g + 0.114 * b) / 255.0
            warmth = (r - b) / 255.0
            return round(luma, 3), round(warmth, 3)
    except Exception:
        return 0.5, 0.0


def _try_transcribe_audio(video_path: Path, work_dir: Path) -> str:
    """多渠道语音转写兜底：优先本地 faster_whisper（若已装）→ SiliconFlow SenseVoice → OpenAI/Groq Whisper 兼容接口。"""
    wav_path = work_dir / "ref_audio.mp3"
    r = run([
        FF, "-hide_banner", "-loglevel", "error", "-y",
        "-i", str(video_path), "-vn", "-ac", "1", "-ar", "16000", "-b:a", "48k", str(wav_path),
    ], timeout=120)
    if r.returncode != 0 or not wav_path.exists() or wav_path.stat().st_size < 800:
        return ""

    # 1) 本地 faster-whisper 优先（离线零成本）
    try:
        from faster_whisper import WhisperModel  # type: ignore
        model = WhisperModel("tiny", device="cpu", compute_type="int8")
        segs, _ = model.transcribe(str(wav_path), language="zh")
        txt = "。".join(s.text.strip() for s in segs if s.text.strip())
        if txt:
            return txt
    except Exception:
        pass

    settings = load_settings()
    llm_cfg = settings.get("llm") or {}
    tts_cfg = settings.get("tts") or {}

    # 2) SiliconFlow SenseVoiceSmall / OpenAI 兼容 ASR
    candidates: list[tuple[str, str, str]] = []
    sf_key = (tts_cfg.get("siliconflow_key") or "").strip()
    if not sf_key and (llm_cfg.get("provider") == "siliconflow"):
        sf_key = (llm_cfg.get("api_key") or "").strip()
    if sf_key:
        candidates.append(("https://api.siliconflow.cn/v1", sf_key, "FunAudioLLM/SenseVoiceSmall"))

    oai_key = (tts_cfg.get("openai_api_key") or llm_cfg.get("api_key") or "").strip()
    oai_base = (tts_cfg.get("openai_base_url") or llm_cfg.get("base_url") or "https://api.openai.com/v1").rstrip("/")
    if oai_key and any(k in oai_base.lower() for k in ("openai", "groq", "siliconflow", "oneapi", "newapi")):
        mdl = "whisper-large-v3-turbo" if "groq" in oai_base.lower() else "whisper-1"
        candidates.append((oai_base, oai_key, mdl))

    from .http_utils import request_with_retry
    for base_url, api_key, model_name in candidates:
        try:
            with open(wav_path, "rb") as f:
                resp = request_with_retry(
                    "POST",
                    f"{base_url}/audio/transcriptions",
                    headers={"Authorization": f"Bearer {api_key}"},
                    files={"file": ("ref_audio.mp3", f, "audio/mpeg")},
                    data={"model": model_name, "language": "zh"},
                    timeout=60,
                    retries=1,
                )
            if resp.status_code == 200:
                text = str(resp.json().get("text") or "").strip()
                if text:
                    return text
        except Exception as e:
            logger.info("参考视频语音转写候选(%s)跳过: %s", model_name, e)
    return ""


def _infer_scene_and_style(aspect: str, duration: float, avg_shot: float,
                           avg_luma: float, avg_warmth: float) -> dict:
    """根据参考视频的画幅、单镜时长、亮度与色温自动匹配最接近的蒸馏场景与参数。"""
    if aspect == "9:16" and avg_shot <= 2.7:
        scene_id = "social"
    elif avg_luma < 0.42 and avg_warmth <= 0.04:
        scene_id = "tech"
    elif avg_shot >= 3.2 and avg_warmth >= 0.03:
        scene_id = "realestate" if aspect == "16:9" else "vlog"
    elif aspect == "9:16":
        scene_id = "social"
    else:
        scene_id = "vlog" if avg_warmth > 0.05 else "tech"

    preset = presets.get_preset(scene_id) or presets.SCENE_PRESETS["vlog"]
    if aspect == "9:16":
        theme_id = "estate_vertical" if scene_id == "realestate" else "vertical_vlog"
    elif aspect == "1:1":
        theme_id = "square_promo"
    else:
        theme_id = preset.theme_id

    transition = "none" if avg_shot < 2.5 else "natural"
    voice_rate = "+10%" if avg_shot < 2.2 else ("+5%" if avg_shot < 2.9 else ("-5%" if avg_shot > 3.8 else "+0%"))
    return {
        "scene": scene_id,
        "scene_name": preset.name,
        "theme_id": theme_id,
        "transition": transition,
        "voice_rate": voice_rate,
        "bgm_volume": preset.bgm_volume,
    }


def analyze_reference_video(pid: str, video_path: Path, filename: str = "") -> dict:
    """完整解析参考视频，输出可一键复刻的结构化蓝图（镜头切点、时长、真实运镜、节奏、色调、画幅、推荐预设与转写文案）。"""
    ref_dir = reference_dir(pid)
    thumbs_dir = ref_dir / "thumbs"
    thumbs_dir.mkdir(parents=True, exist_ok=True)
    for old in thumbs_dir.glob("*.jpg"):
        try:
            old.unlink()
        except OSError:
            pass

    info = probe_media(video_path)
    w = int(info.get("width") or 0)
    h = int(info.get("height") or 0)
    fps = round(float(info.get("fps") or 30.0), 2)
    duration = round(float(info.get("duration") or 0.0), 2)
    has_audio = bool(info.get("has_audio"))
    if duration <= 0:
        raise ValueError("无法读取参考视频时长，请确认文件未损坏")

    aspect, orientation = _classify_aspect(w, h)
    analysis = analyzer.analyze_video(video_path)
    cuts = [float(c) for c in (analysis.get("scene_cuts") or []) if 0.4 < float(c) < duration - 0.3]
    energy = analysis.get("energy") or []

    bounds = [0.0] + cuts + [duration]
    bounds = sorted(set(round(b, 2) for b in bounds))
    if len(bounds) <= 2 and duration >= 6.0:
        n_auto = max(3, min(10, round(duration / 3.5)))
        step = duration / n_auto
        bounds = [round(i * step, 2) for i in range(n_auto)] + [duration]

    merged_bounds = [bounds[0]]
    for b in bounds[1:-1]:
        if b - merged_bounds[-1] >= 0.85:
            merged_bounds.append(b)
    merged_bounds.append(bounds[-1])

    if len(merged_bounds) - 1 > 18:
        step_idx = (len(merged_bounds) - 1) / 18.0
        picked = [merged_bounds[0]]
        for k in range(1, 18):
            picked.append(merged_bounds[int(round(k * step_idx))])
        picked.append(merged_bounds[-1])
        merged_bounds = sorted(set(picked))

    shots: list[dict] = []
    lumas: list[float] = []
    warmths: list[float] = []
    for i in range(len(merged_bounds) - 1):
        st = round(merged_bounds[i], 2)
        ed = round(merged_bounds[i + 1], 2)
        dur = round(max(0.6, ed - st), 2)
        mid = st + dur * 0.45
        thumb_name = f"shot_{i:02d}.jpg"
        thumb_path = thumbs_dir / thumb_name
        has_thumb = _extract_shot_thumb(video_path, mid, thumb_path)
        luma, warmth = _image_tone_stats(thumb_path) if has_thumb else (0.5, 0.0)
        lumas.append(luma)
        warmths.append(warmth)

        shot_energy = 0.5
        if energy:
            a_i = max(0, int(st / 0.5))
            b_i = max(a_i + 1, min(len(energy), int(math.ceil(ed / 0.5))))
            seg_e = energy[a_i:b_i]
            if seg_e:
                shot_energy = round(sum(seg_e) / len(seg_e), 3)

        role = "钩子开场" if i == 0 else ("收尾引导" if i == len(merged_bounds) - 2 else f"主体镜头 {i}")
        fallback_eff = "zoom_in" if i == 0 else ("kenburns" if dur >= 3.0 else ("none" if dur < 2.0 else "zoom_out"))
        effect = _detect_shot_motion_from_video(video_path, st, dur, ref_dir, i, fallback=fallback_eff)
        shots.append({
            "index": i + 1,
            "start": st,
            "end": ed,
            "duration": dur,
            "role": role,
            "energy": shot_energy,
            "luma": luma,
            "effect": effect,
            "thumb_url": f"/api/projects/{pid}/reference/thumbs/{thumb_name}" if has_thumb else None,
            "caption": "",
        })

    avg_shot = round(sum(s["duration"] for s in shots) / max(1, len(shots)), 2)
    avg_luma = round(sum(lumas) / max(1, len(lumas)), 3)
    avg_warmth = round(sum(warmths) / max(1, len(warmths)), 3)
    style = _infer_scene_and_style(aspect, duration, avg_shot, avg_luma, avg_warmth)
    transcript = _try_transcribe_audio(video_path, ref_dir) if has_audio else ""

    blueprint = {
        "filename": filename or video_path.name,
        "path": str(video_path.relative_to(store.project_dir(pid))),
        "duration": duration,
        "width": w,
        "height": h,
        "fps": fps,
        "aspect": aspect,
        "orientation": orientation,
        "has_audio": has_audio,
        "shot_count": len(shots),
        "avg_shot_sec": avg_shot,
        "hook_sec": shots[0]["duration"] if shots else 0.0,
        "avg_luma": avg_luma,
        "avg_warmth": avg_warmth,
        "transcript": transcript,
        "recommended": style,
        "shots": shots,
        "summary": (
            f"画幅 {aspect} · 时长 {duration:.1f}s · {len(shots)} 镜 · "
            f"均镜 {avg_shot:.1f}s · 开头钩子 {shots[0]['duration']:.1f}s · "
            f"推荐「{style['scene_name']}」节奏"
        ),
    }
    return blueprint


def trim_line_to_shot_budget(text: str, shot_dur: float, cps: float = 4.4) -> str:
    """严格节奏复刻下按单镜可用发声时长裁剪/精简句子，避免单句字数远超原镜头容纳上限。"""
    raw = (text or "").strip()
    if not raw:
        return ""
    usable = max(0.50, float(shot_dur) - 0.26)
    budget = max(4, int(math.floor(usable * cps)))
    spoken = re.sub(r"[\s，、；：。！？,.!?;:…“”\"'（）()【】\[\]]", "", raw)
    if len(spoken) <= budget:
        return raw

    clauses = [c.strip() for c in re.findall(r"[^，、；：。！？,;:!?]+[，、；：。！？,;:!?]*", raw) if c.strip()]
    acc = ""
    acc_len = 0
    for cl in clauses:
        cl_len = len(re.sub(r"[\s，、；：。！？,.!?;:…“”\"'（）()【】\[\]]", "", cl))
        if acc and acc_len + cl_len > budget:
            break
        if not acc and cl_len > budget:
            # 首分句仍超长：截取前 budget 个有效字符并补句号
            core = re.sub(r"[，、；：,;:]+$", "", cl)[:budget].rstrip("，、；：。！？,.!?;:")
            return (core + "。") if core else raw[:budget]
        acc += cl
        acc_len += cl_len
    acc = re.sub(r"[，、；：,;:]+$", "。", acc)
    if acc and acc[-1] not in "。！？!?":
        acc += "。"
    return acc or (raw[:budget] + "。")


def _build_replica_texts(blueprint: dict, topic: str, custom_script: str = "",
                         timing_mode: str = "strict_rhythm") -> tuple[list[str], str]:
    """按参考视频的分镜数量和单镜时长生成严格对齐镜头数的复刻文案。"""
    shots = blueprint.get("shots") or []
    n = max(1, len(shots))
    rec = blueprint.get("recommended") or {}
    scene = rec.get("scene") or "vlog"
    preset = presets.get_preset(scene)
    strict = (timing_mode == "strict_rhythm")

    # 1) 用户手写文案或参考视频转写文本优先
    seed_text = (custom_script or "").strip() or (blueprint.get("transcript") or "").strip()
    if seed_text:
        max_c = preset.max_chars if preset else 16
        parts = script_gen.split_sentences(seed_text, max_chars=max_c)
        if parts:
            src_tag = "reference" if not custom_script else "user"
            if len(parts) > n:
                grouped: list[str] = []
                for i in range(n):
                    a = int(i * len(parts) / n)
                    b = max(a + 1, int((i + 1) * len(parts) / n))
                    grouped.append("".join(parts[a:b]))
                parts = grouped
            elif len(parts) < n:
                while len(parts) < n:
                    parts.append(parts[-1])
            parts = parts[:n]
            if strict and not custom_script:
                parts = [trim_line_to_shot_budget(p, float(shots[i].get("duration") or 3.0)) for i, p in enumerate(parts)]
            return parts, src_tag

    # 2) 若配置了 LLM，要求严格输出 n 行且字数贴合每镜时长
    t = (topic or blueprint.get("filename") or "同款爆款视频").strip()
    if providers.is_llm_ready():
        shot_spec = "\n".join(
            f"{s['index']}. [{s['role']}] 严格 {s['duration']:.1f}s（硬性上限 {max(4, int(max(0.5, s['duration'] - 0.26) * 4.3))} 字）"
            for s in shots
        )
        prompt = (
            f"请严格按下面参考视频的 {n} 镜节奏蓝图，为主题「{t}」撰写一套完整复刻口播文案：\n"
            f"参考节奏：{blueprint.get('summary', '')}\n"
            f"镜头节拍：\n{shot_spec}\n"
            + (f"\n{preset.director_rules}\n" if preset else "")
            + f"要求：严格输出 {n} 行，每行以“编号. ”开头（1. 到 {n}.），字数不得超过对应镜头的硬性上限；"
              "口语化、有前1.3秒钩子与结尾引导，不要标题或多余解释。"
        )
        try:
            raw = providers.chat(
                [{"role": "system", "content": "你是爆款短视频复刻编剧，只输出带编号的逐镜文案。"},
                 {"role": "user", "content": prompt}],
                temperature=0.7, max_tokens=1500,
            )
            parsed = script_gen._parse_numbered_lines(raw, n)
            if parsed:
                if strict:
                    parsed = [trim_line_to_shot_budget(p, float(shots[i].get("duration") or 3.0)) for i, p in enumerate(parsed)]
                return parsed, "llm_replica"
        except Exception as e:
            logger.warning("LLM 复刻文案生成失败，回退本地节奏引擎: %s", e)

    # 3) 本地场景模板按精确镜头数 n 展开
    raw_local = script_gen.local_generate(
        t,
        tone=preset.tone if preset else "自然流畅",
        duration=int(round(blueprint.get("duration") or 30)),
        scene=scene,
    )
    lines = [ln.strip() for ln in raw_local.splitlines() if ln.strip()]
    if len(lines) < n and preset and preset.local_bodies:
        bodies = [b.format(t=t, aud="观众", sec=int(blueprint.get("duration") or 30)) for b in preset.local_bodies]
        idx = 0
        while len(lines) < n:
            lines.insert(max(1, len(lines) - 1), bodies[idx % len(bodies)])
            idx += 1
    elif len(lines) > n:
        if n == 1:
            lines = [lines[0]]
        elif n == 2:
            lines = [lines[0], lines[-1]]
        else:
            mid = lines[1:-1]
            picked = [mid[int(i * len(mid) / (n - 2))] for i in range(n - 2)]
            lines = [lines[0]] + picked + [lines[-1]]
    lines = lines[:n]
    if strict:
        lines = [trim_line_to_shot_budget(ln, float(shots[i].get("duration") or 3.0)) for i, ln in enumerate(lines)]
    return lines, "local_replica"


def build_replicated_storyboard(pid: str, blueprint: dict, visual_assets: list,
                                topic: str = "", custom_script: str = "",
                                timing_mode: str = "strict_rhythm") -> dict:
    """将参考视频蓝图一键复刻到用户自有素材上，生成精确对齐镜头节拍的分镜列表。"""
    from collections import defaultdict
    from .matcher import pick_segment_start

    t_mode = (timing_mode or "strict_rhythm").strip().lower()
    if t_mode not in VALID_TIMING_MODES:
        raise ValueError(f"不支持的复刻节奏模式：{timing_mode!r}（可选 strict_rhythm | voice_complete）")

    shots = blueprint.get("shots") or []
    if not shots:
        raise ValueError("参考视频蓝图为空，请先上传并分析参考视频")
    if not visual_assets:
        raise ValueError("请先上传至少 1 张图片或视频作为你自己的替换素材")

    texts, script_source = _build_replica_texts(blueprint, topic, custom_script, timing_mode=t_mode)
    rec = dict(blueprint.get("recommended") or {})
    # 严格节奏复刻默认使用利落硬切（none），避免 xfade 重叠吞掉总时长导致切点漂移
    default_trans = "none" if t_mode == "strict_rhythm" else (rec.get("transition") or "natural")
    rec["transition"] = default_trans

    n_shots = len(shots)
    n_vis = len(visual_assets)
    used_ranges: dict[str, list[tuple[float, float]]] = defaultdict(list)

    lines: list[dict] = []
    for i, sh in enumerate(shots):
        a = visual_assets[i % n_vis] if n_vis < n_shots else visual_assets[min(n_vis - 1, int(i * n_vis / n_shots))]
        target_dur = float(sh.get("duration") or 3.0)
        start = 0.0
        if a.kind == "video" and a.duration > 0:
            start, _ = pick_segment_start(a, target_dur, used_ranges[a.id])
            used_ranges[a.id].append((start, start + target_dur))
        lines.append({
            "asset_id": a.id,
            "asset_start": round(start, 2),
            "duration": round(target_dur, 2),
            "target_duration": round(target_dur, 2),
            "text": texts[i] if i < len(texts) else f"第{i + 1}镜。",
            "title": "",
            "effect": sh.get("effect") or "kenburns",
            "transition": default_trans,
            "reason": f"复刻第{i + 1}镜（{target_dur:.1f}s · {sh.get('effect', 'kenburns')}）",
            "asset_name": a.name,
            "caption": a.caption or "",
            "kind": a.kind,
            "thumb_url": f"/api/projects/{pid}/assets/{a.id}/thumb" if a.thumb else None,
        })

    return {
        "lines": lines,
        "script": "\n".join(l["text"] for l in lines),
        "script_source": script_source,
        "timing_mode": t_mode,
        "recommended": rec,
        "aspect": blueprint.get("aspect", "16:9"),
        "orientation": blueprint.get("orientation", "horizontal"),
    }
