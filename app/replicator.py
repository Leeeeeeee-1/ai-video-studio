"""一键复刻参考视频引擎：上传参考视频 → 拆解画幅/镜头切点/节奏/能量/色调/口播 → 一键复刻到自有素材。"""
from __future__ import annotations

import logging
import math
from pathlib import Path
from PIL import Image, ImageStat

from . import analyzer, presets, providers, script_gen, store
from .config import ffmpeg_exe, load_settings
from .ffmpeg_utils import probe_media, run

logger = logging.getLogger("video_studio")
FF = ffmpeg_exe()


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


def _extract_shot_thumb(video_path: Path, ts: float, dst: Path) -> bool:
    dst.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        FF, "-hide_banner", "-loglevel", "error", "-y",
        "-ss", f"{max(0.0, ts):.2f}", "-i", str(video_path),
        "-frames:v", "1", "-vf", "scale='min(480,iw)':-2", "-q:v", "3", str(dst),
    ]
    r = run(cmd, timeout=60)
    return r.returncode == 0 and dst.exists() and dst.stat().st_size > 0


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
    """若配置了 OpenAI 兼容 API Key，尝试调用 /audio/transcriptions 提取参考视频口播全文；失败则静默返回空。"""
    settings = load_settings()
    llm_cfg = settings.get("llm") or {}
    tts_cfg = settings.get("tts") or {}
    api_key = (tts_cfg.get("openai_api_key") or llm_cfg.get("api_key") or "").strip()
    base_url = (tts_cfg.get("openai_base_url") or llm_cfg.get("base_url") or "https://api.openai.com/v1").rstrip("/")
    if not api_key or "openai" not in base_url.lower():
        return ""
    wav_path = work_dir / "ref_audio.mp3"
    r = run([
        FF, "-hide_banner", "-loglevel", "error", "-y",
        "-i", str(video_path), "-vn", "-ac", "1", "-ar", "16000", "-b:a", "48k", str(wav_path),
    ], timeout=120)
    if r.returncode != 0 or not wav_path.exists() or wav_path.stat().st_size < 1000:
        return ""
    try:
        from .http_utils import request_with_retry
        with open(wav_path, "rb") as f:
            resp = request_with_retry(
                "POST",
                f"{base_url}/audio/transcriptions",
                headers={"Authorization": f"Bearer {api_key}"},
                files={"file": ("ref_audio.mp3", f, "audio/mpeg")},
                data={"model": "whisper-1", "language": "zh"},
                timeout=60,
                retries=1,
            )
        if resp.status_code == 200:
            data = resp.json()
            return str(data.get("text") or "").strip()
    except Exception as e:
        logger.info("参考视频语音转写跳过/回退: %s", e)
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
    # 保持参考视频原画幅优先级最高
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
    """完整解析参考视频，输出可一键复刻的结构化蓝图（镜头切点、时长、节奏、色调、画幅、推荐预设与转写文案）。"""
    ref_dir = reference_dir(pid)
    thumbs_dir = ref_dir / "thumbs"
    thumbs_dir.mkdir(parents=True, exist_ok=True)
    # 清理旧缩略图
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

    # 若原视频是一镜到底（切点过少），按 3.5 秒自然节拍等分，保证复刻时有明确分镜节奏
    bounds = [0.0] + cuts + [duration]
    bounds = sorted(set(round(b, 2) for b in bounds))
    if len(bounds) <= 2 and duration >= 6.0:
        n_auto = max(3, min(10, round(duration / 3.5)))
        step = duration / n_auto
        bounds = [round(i * step, 2) for i in range(n_auto)] + [duration]

    # 合并过短碎片镜头（<0.8s），避免复刻分镜过于零碎
    merged_bounds = [bounds[0]]
    for b in bounds[1:-1]:
        if b - merged_bounds[-1] >= 0.85:
            merged_bounds.append(b)
    merged_bounds.append(bounds[-1])

    # 限制最多 18 个镜头（超长视频自动均匀采样关键节拍）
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

        # 计算该镜头对应的音频能量
        shot_energy = 0.5
        if energy:
            a_i = max(0, int(st / 0.5))
            b_i = max(a_i + 1, min(len(energy), int(math.ceil(ed / 0.5))))
            seg_e = energy[a_i:b_i]
            if seg_e:
                shot_energy = round(sum(seg_e) / len(seg_e), 3)

        role = "钩子开场" if i == 0 else ("收尾引导" if i == len(merged_bounds) - 2 else f"主体镜头 {i}")
        effect = "zoom_in" if i == 0 else ("kenburns" if dur >= 3.0 else ("none" if dur < 2.0 else "zoom_out"))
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


def _build_replica_texts(blueprint: dict, topic: str, custom_script: str = "") -> tuple[list[str], str]:
    """按参考视频的分镜数量和单镜时长生成严格对齐镜头数的复刻文案。"""
    shots = blueprint.get("shots") or []
    n = max(1, len(shots))
    rec = blueprint.get("recommended") or {}
    scene = rec.get("scene") or "vlog"
    preset = presets.get_preset(scene)

    # 1) 用户手写文案或参考视频转写文本优先
    seed_text = (custom_script or "").strip() or (blueprint.get("transcript") or "").strip()
    if seed_text:
        max_c = preset.max_chars if preset else 16
        parts = script_gen.split_sentences(seed_text, max_chars=max_c)
        if parts:
            if len(parts) == n:
                return parts, "reference" if not custom_script else "user"
            if len(parts) > n:
                # 均匀合并到恰好 n 镜
                grouped: list[str] = []
                for i in range(n):
                    a = int(i * len(parts) / n)
                    b = max(a + 1, int((i + 1) * len(parts) / n))
                    grouped.append("".join(parts[a:b]))
                return grouped, "reference" if not custom_script else "user"
            # 不足 n 句则拆长句或温和补齐
            while len(parts) < n:
                parts.append(parts[-1])
            return parts[:n], "reference" if not custom_script else "user"

    # 2) 若配置了 LLM，要求严格输出 n 行且字数贴合每镜时长
    t = (topic or blueprint.get("filename") or "同款爆款视频").strip()
    if providers.is_llm_ready():
        shot_spec = "\n".join(
            f"{s['index']}. [{s['role']}] 约 {s['duration']:.1f}s（建议 {max(6, int(s['duration'] * 4))} 字以内）"
            for s in shots
        )
        prompt = (
            f"请严格按下面参考视频的 {n} 镜节奏蓝图，为主题「{t}」撰写一套完整复刻口播文案：\n"
            f"参考节奏：{blueprint.get('summary', '')}\n"
            f"镜头节拍：\n{shot_spec}\n"
            + (f"\n{preset.director_rules}\n" if preset else "")
            + f"要求：严格输出 {n} 行，每行以“编号. ”开头（1. 到 {n}.），与参考镜头一一对应；"
              "口语化、有前1.3秒钩子与结尾引导，不要标题或多余解释。"
        )
        try:
            raw = providers.chat(
                [{"role": "system", "content": "你是爆款短视频复刻编剧，只输出带编号的逐镜文案。"},
                 {"role": "user", "content": prompt}],
                temperature=0.75, max_tokens=1500,
            )
            parsed = script_gen._parse_numbered_lines(raw, n)
            if parsed:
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
        # 保留首句钩子 + 尾句引导，中间均匀截取
        if n == 1:
            lines = [lines[0]]
        elif n == 2:
            lines = [lines[0], lines[-1]]
        else:
            mid = lines[1:-1]
            picked = [mid[int(i * len(mid) / (n - 2))] for i in range(n - 2)]
            lines = [lines[0]] + picked + [lines[-1]]
    return lines[:n], "local_replica"


def build_replicated_storyboard(pid: str, blueprint: dict, visual_assets: list,
                                topic: str = "", custom_script: str = "") -> dict:
    """将参考视频蓝图一键复刻到用户自有素材上，生成精确对齐镜头节拍的分镜列表。"""
    from collections import defaultdict
    from .matcher import pick_segment_start

    shots = blueprint.get("shots") or []
    if not shots:
        raise ValueError("参考视频蓝图为空，请先上传并分析参考视频")
    if not visual_assets:
        raise ValueError("请先上传至少 1 张图片或视频作为你自己的替换素材")

    texts, script_source = _build_replica_texts(blueprint, topic, custom_script)
    rec = blueprint.get("recommended") or {}
    default_trans = rec.get("transition") or "natural"
    n_shots = len(shots)
    n_vis = len(visual_assets)
    used_ranges: dict[str, list[tuple[float, float]]] = defaultdict(list)

    lines: list[dict] = []
    for i, sh in enumerate(shots):
        # 优先按顺序循环铺满用户自有素材，避免单素材重复枯燥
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
            "text": texts[i] if i < len(texts) else f"第 {i + 1} 镜画面展示。",
            "title": "",
            "effect": sh.get("effect") or "kenburns",
            "transition": default_trans,
            "reason": f"复刻原片第{i + 1}镜（{target_dur:.1f}s · {sh.get('role', '')}）",
            "asset_name": a.name,
            "caption": a.caption or "",
            "kind": a.kind,
            "thumb_url": f"/api/projects/{pid}/assets/{a.id}/thumb" if a.thumb else None,
        })

    return {
        "lines": lines,
        "script": "\n".join(l["text"] for l in lines),
        "script_source": script_source,
        "recommended": rec,
        "aspect": blueprint.get("aspect", "16:9"),
        "orientation": blueprint.get("orientation", "horizontal"),
    }
