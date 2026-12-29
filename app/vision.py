"""视觉内容识别 + AI 导演分镜编排。

1. describe_asset: 调用多模态视觉 API 识别图片或视频关键帧，输出画面描述、标签、氛围与建议运镜。
2. direct_storyboard: 基于识别出的所有素材画面内容 + 用户文字介绍或主题，由大模型决定
   每句口播配哪张图/哪段视频、镜头顺序、屏幕短标题、运镜方式与转场风格。
"""
from __future__ import annotations

import base64
import io
import json
import logging
import re
import tempfile
from collections import defaultdict
from pathlib import Path

from PIL import Image

from . import providers
from .config import ffmpeg_exe
from .ffmpeg_utils import run
from .matcher import pick_segment_start
from .script_gen import estimate_duration

logger = logging.getLogger("video_studio.vision")
FF = ffmpeg_exe()
VALID_EFFECTS = {"none", "zoom_in", "zoom_out", "kenburns"}
VALID_TRANSITIONS = {"natural", "fade", "fadeblack", "dissolve", "slideleft", "slideright", "circleopen", "zoomin", "none"}


def _encode_image_b64(path: Path, max_side: int = 768) -> str:
    with Image.open(path) as im:
        im = im.convert("RGB")
        im.thumbnail((max_side, max_side))
        buf = io.BytesIO()
        im.save(buf, format="JPEG", quality=80)
        return base64.b64encode(buf.getvalue()).decode("ascii")


def _extract_video_frames_b64(path: Path, duration: float, count: int = 3) -> list[str]:
    """从视频均匀抽取 2~3 张关键帧并编码为 base64 JPEG。"""
    dur = max(0.0, float(duration or 0.0))
    fracs = (0.15, 0.5, 0.85)[: max(1, count)] if dur >= 2.0 else (0.2,)
    out: list[str] = []
    with tempfile.TemporaryDirectory() as td:
        for i, frac in enumerate(fracs):
            t = max(0.0, dur * frac)
            fp = Path(td) / f"kf_{i}.jpg"
            cmd = [FF, "-hide_banner", "-loglevel", "error", "-y",
                   "-ss", f"{t:.2f}", "-i", str(path), "-frames:v", "1",
                   "-vf", "scale=640:-2", str(fp)]
            r = run(cmd, timeout=60)
            if r.returncode == 0 and fp.exists() and fp.stat().st_size > 0:
                try:
                    out.append(_encode_image_b64(fp, max_side=640))
                except Exception:
                    pass
    return out


def _parse_json_obj(text: str) -> dict | None:
    """容错解析模型返回的 JSON 对象（支持 ```json 代码块及前后解释文本）。"""
    if not text:
        return None
    s = text.strip()
    m = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", s, flags=re.S)
    if m:
        s = m.group(1)
    else:
        i = s.find("{")
        j = s.rfind("}")
        if i >= 0 and j > i:
            s = s[i: j + 1]
    try:
        obj = json.loads(s)
        return obj if isinstance(obj, dict) else None
    except Exception:
        return None


def describe_image_local(
    im: Image.Image,
    filename: str = "",
    kind: str = "image",
    duration: float = 0.0,
) -> dict:
    """零云端依赖的本地计算机视觉画面理解引擎（NumPy + Pillow）：
    基于色彩分布、空间上下分区（天空/地面）、肤色先验、中心/边缘锐度比（景深特写）与亮度对比度，
    为 IMG_xxxx 等无语义命名的实拍素材生成准确的中文画面描述、语义标签、氛围与推荐运镜。
    """
    import numpy as np

    rgb = im.convert("RGB").resize((128, 128), Image.BILINEAR)
    arr = np.asarray(rgb, dtype=np.float32)
    r, g, b = arr[:, :, 0], arr[:, :, 1], arr[:, :, 2]
    lum = 0.299 * r + 0.587 * g + 0.114 * b
    max_c = np.maximum(np.maximum(r, g), b)
    min_c = np.minimum(np.minimum(r, g), b)
    sat = (max_c - min_c) / (max_c + 1.0)
    warm = (r - b) / 255.0

    mean_lum = float(lum.mean())
    mean_sat = float(sat.mean())
    mean_warm = float(warm.mean())

    # 梯度锐度与中心景深比（中心主体锐度 vs 四周背景锐度）
    gx = np.abs(np.diff(lum, axis=1, prepend=lum[:, :1]))
    gy = np.abs(np.diff(lum, axis=0, prepend=lum[:1, :]))
    grad = gx + gy
    center_grad = float(grad[32:96, 32:96].mean())
    border_mask = np.ones((128, 128), dtype=bool)
    border_mask[28:100, 28:100] = False
    border_grad = float(grad[border_mask].mean())
    border_std = float(lum[border_mask].std())
    center_std = float(lum[32:96, 32:96].std())
    center_focus = center_grad / (border_grad + 1.5)

    # 1) 上部天空蓝青检测 & 自然绿植检测
    top_r, top_g, top_b, top_lum = r[:44, :], g[:44, :], b[:44, :], lum[:44, :]
    sky_mask = (top_b > top_r + 14) & (top_b >= top_g - 8) & (top_lum > 90)
    sky_ratio = float(sky_mask.mean())
    green_mask = (g > r + 10) & (g > b + 12) & (lum > 35)
    green_ratio = float(green_mask.mean())

    # 2) 中上部人像肤色区域检测
    c_r, c_g, c_b = r[16:104, 24:104], g[16:104, 24:104], b[16:104, 24:104]
    skin_mask = (
        (c_r > 80) & (c_g > 40) & (c_b > 25)
        & (c_r > c_g + 10) & (c_r > c_b + 18)
        & (c_r - np.minimum(c_g, c_b) > 18)
        & (c_b < 210)
    )
    skin_ratio = float(skin_mask.mean())

    tags: list[str] = []
    mood = "自然"
    eff = "kenburns"
    subject_desc = "实拍画面"

    # 文件名自带房间/场景线索优先融合
    stem = Path(filename or "").stem.lower()
    from .realestate import ROOM_RULES
    detected_room = ""
    for room, kws in ROOM_RULES:
        if any(k.lower() in stem for k in kws):
            detected_room = room
            tags.append(room)
            break

    if detected_room:
        light_adj = "采光通透、明亮开阔" if mean_lum >= 125 else ("暖光温馨" if mean_warm > 0.04 else "整洁大方")
        subject_desc = f"{light_adj}的{detected_room}空间实景"
        tags.extend(["房产", "室内"])
        mood = "温馨" if mean_warm >= 0 else "高级"
        eff = "kenburns"
    elif sky_ratio >= 0.22 or green_ratio >= 0.16:
        tags.extend(["风景", "户外"])
        if sky_ratio >= 0.22 and green_ratio >= 0.12:
            subject_desc = "蓝天与自然绿意交融的户外风景画面"
        elif sky_ratio >= 0.22:
            subject_desc = "视野开阔的晴朗天空与户外远景画面"
        else:
            subject_desc = "绿意盎然的自然生态户外实拍画面"
        mood = "自然"
        eff = "kenburns"
    elif mean_lum < 78.0:
        blue_tech = float(((b > r + 14) & (lum > 28)).mean())
        if blue_tech >= 0.12 or (center_focus >= 1.35 and mean_warm < 0.02):
            tags.extend(["科技", "产品", "演示"])
            subject_desc = "深色调高对比度的科技数码或屏幕演示画面"
            mood = "科技"
            eff = "zoom_in"
        else:
            tags.extend(["城市"])
            subject_desc = "光影层次丰富的暗调城市夜景氛围画面"
            mood = "高级"
            eff = "kenburns"
    elif center_focus >= 1.45 or (border_std < 18.0 and center_std > 26.0):
        if mean_warm > 0.11 and mean_sat > 0.34:
            tags.extend(["美食", "特写"])
            subject_desc = "色泽饱满诱人的美食佳肴近景特写画面"
            mood = "温馨"
            eff = "zoom_in"
        elif skin_ratio >= 0.18:
            tags.extend(["人物", "特写"])
            subject_desc = "主体清晰突出的人物近景出镜特写画面"
            mood = "活力"
            eff = "zoom_in"
        else:
            tags.extend(["产品", "特写"])
            subject_desc = "背景虚化干净、主体质感突出的产品细节特写"
            mood = "高级"
            eff = "zoom_out"
    elif skin_ratio >= 0.16 and mean_sat > 0.22:
        tags.extend(["人物"])
        subject_desc = "自然生动的人物日常实拍画面"
        mood = "活力"
        eff = "zoom_in"
    elif mean_warm > 0.025 and mean_lum >= 85.0:
        if mean_sat > 0.38 and mean_warm > 0.14:
            tags.extend(["美食", "室内"])
            subject_desc = "暖色调高饱和的生活美食或好物实拍画面"
        else:
            tags.extend(["室内"])
            subject_desc = "光线柔和通透的温馨室内空间实景画面"
        mood = "温馨"
        eff = "kenburns"
    else:
        tags.extend(["城市" if mean_warm <= 0.0 else "室内"])
        light_tag = "明快清晰" if mean_lum >= 135 else "层次均衡"
        subject_desc = f"{light_tag}的{'动态视频' if kind == 'video' else '实拍镜头'}画面"
        mood = "高级"
        eff = "kenburns"

    if kind == "video" and duration >= 4.0:
        subject_desc += f"（视频时长 {duration:.1f} 秒）"
    dedup_tags = list(dict.fromkeys(tags))[:6]
    return {
        "caption": subject_desc,
        "tags": dedup_tags,
        "mood": mood,
        "suggested_effect": eff,
        "source": "local_cv",
    }


def describe_asset_local(path: Path, kind: str, duration: float = 0.0, filename: str = "") -> dict | None:
    """对本地图片或视频关键帧执行零 API 视觉理解，返回 {caption, tags, mood, suggested_effect, source}。"""
    if kind not in ("image", "video") or not path or not path.exists():
        return None
    fname = filename or path.name
    try:
        if kind == "image":
            with Image.open(path) as im:
                return describe_image_local(im, filename=fname, kind=kind, duration=duration)
        with tempfile.TemporaryDirectory() as td:
            fp = Path(td) / "kf.jpg"
            t = max(0.0, float(duration or 0.0) * 0.35)
            r = run([
                FF, "-hide_banner", "-loglevel", "error", "-y",
                "-ss", f"{t:.2f}", "-i", str(path), "-frames:v", "1",
                "-vf", "scale=320:-2", str(fp),
            ], timeout=45)
            if r.returncode == 0 and fp.exists() and fp.stat().st_size > 0:
                with Image.open(fp) as im:
                    return describe_image_local(im, filename=fname, kind=kind, duration=duration)
    except Exception as e:
        logger.debug("本地视觉特征识别跳过(%s): %s", path.name, e)
    return None


def describe_asset(path: Path, kind: str, duration: float = 0.0,
                   override: dict | None = None,
                   allow_local_fallback: bool = False,
                   filename: str = "") -> dict | None:
    """识别单个图片/视频画面内容：优先多模态云端视觉模型；未配置或异常时可选无缝回退本地 CV 引擎。"""
    if kind not in ("image", "video") or not path or not path.exists():
        return None
    if not providers.is_vision_ready(override):
        return describe_asset_local(path, kind, duration, filename=filename) if allow_local_fallback else None
    try:
        if kind == "image":
            frames = [_encode_image_b64(path, max_side=768)]
        else:
            frames = _extract_video_frames_b64(path, duration, count=3)
        if not frames:
            return describe_asset_local(path, kind, duration, filename=filename) if allow_local_fallback else None
        prompt = (
            f"这是用户上传用于短视频剪辑的{'多帧视频关键画面' if kind == 'video' else '图片素材'}。"
            "请准确客观地描述画面内容，仅输出严格 JSON（不要其他文字）：\n"
            '{"caption":"20~50字简洁具体的中文画面描述（说明主体、场景、动作或细节）",'
            '"tags":["3~5个中文关键词标签"],'
            '"mood":"画面氛围（如温馨/科技/活力/高级/自然）",'
            '"suggested_effect":"zoom_in 或 zoom_out 或 kenburns"}'
        )
        raw = providers.chat_vision(
            prompt, frames,
            system="你是专业视频素材视觉分析助手，只输出合法 JSON。",
            override=override, temperature=0.2, max_tokens=300, timeout=60,
        )
        data = _parse_json_obj(raw)
        if not data:
            caption = providers.strip_markdown(raw)[:80]
            if caption:
                return {"caption": caption, "tags": [], "mood": "", "suggested_effect": "kenburns", "source": "cloud_vlm"}
            return describe_asset_local(path, kind, duration, filename=filename) if allow_local_fallback else None
        caption = str(data.get("caption") or "").strip()[:120]
        tags = [str(t).strip() for t in (data.get("tags") or []) if str(t).strip()][:8]
        mood = str(data.get("mood") or "").strip()[:20]
        eff = str(data.get("suggested_effect") or "kenburns").strip()
        if eff not in VALID_EFFECTS:
            eff = "kenburns"
        if not caption:
            return describe_asset_local(path, kind, duration, filename=filename) if allow_local_fallback else None
        return {"caption": caption, "tags": tags, "mood": mood, "suggested_effect": eff, "source": "cloud_vlm"}
    except Exception as e:
        logger.warning("视觉识别失败(%s): %s", path.name, e)
        return describe_asset_local(path, kind, duration, filename=filename) if allow_local_fallback else None


def direct_storyboard(
    assets: list,
    *,
    mode: str = "text",
    script: str = "",
    topic: str = "",
    tone: str = "专业、自然、有感染力",
    duration: int = 30,
    extra: str = "",
    scene: str = "",
    override: dict | None = None,
) -> dict | None:
    """AI 导演编排：根据已识别的素材画面内容 + 用户文字介绍/主题，生成声画精准匹配的分镜方案。

    返回 {"shots": [{asset_id, asset_start, text, title, effect, transition, reason}], "script", "script_source"}
    未配置 LLM 或调用失败时返回 None（由调用方优雅回退本地算法）。
    """
    from .presets import get_preset

    visual = [a for a in assets if getattr(a, "kind", "") in ("image", "video")]
    if not visual or not providers.is_llm_ready(override):
        return None

    preset = get_preset(scene)
    asset_catalog = []
    for idx, a in enumerate(visual):
        item = {
            "index": idx + 1,
            "asset_id": a.id,
            "name": a.name,
            "kind": a.kind,
            "duration_sec": round(float(getattr(a, "duration", 0.0) or 0.0), 1),
            "caption": (getattr(a, "caption", "") or "").strip() or a.name,
            "tags": (getattr(a, "tags", None) or [])[:6],
        }
        vm = getattr(a, "vision_meta", None) or {}
        if vm.get("mood"):
            item["mood"] = vm["mood"]
        if vm.get("suggested_effect"):
            item["suggested_effect"] = vm["suggested_effect"]
        asset_catalog.append(item)

    catalog_json = json.dumps(asset_catalog, ensure_ascii=False, indent=2)
    scene_rules = (
        f"\n{preset.director_rules}\n"
        f"单镜口播建议不超过 {preset.max_chars} 字（目标单镜时长 {preset.shot_sec_range[0]}–{preset.shot_sec_range[1]} 秒），"
        f"默认转场倾向 `{preset.transition}`。\n"
        if preset else ""
    )
    if mode == "text" and script.strip():
        task_prompt = (
            f"用户提供了一段文字介绍，请将其自然拆分成若干句口播分镜（保留用户的核心原意，不要编造事实），"
            f"并根据每个素材的画面描述（caption），把每一句精准匹配到最契合的素材 asset_id。\n"
            f"用户文字介绍：\n{script.strip()}\n"
            + scene_rules
        )
        default_source = "user"
    else:
        target_chars = max(40, int(duration or 30) * 4)
        task_prompt = (
            f"请作为短视频总导演，严格结合下面素材库中每个画面的真实内容（caption），"
            f"围绕主题撰写一套声画同步的口播分镜脚本（有开场吸引、主体介绍、结尾引导）。\n"
            f"主题：{topic or '精彩视频介绍'}\n"
            f"风格：{tone}\n"
            f"目标总时长：约 {duration} 秒（总字数约 {target_chars} 字）\n"
            + (f"补充要求：{extra}\n" if extra else "")
            + scene_rules
            + "请尽量让每个重要素材都能在最合适的顺序出场，口播内容要与所配画面高度吻合。\n"
        )
        default_source = "llm"

    prompt = (
        f"可用实拍素材库（共 {len(asset_catalog)} 个）：\n{catalog_json}\n\n"
        "可选代码动效镜头（仅在需要展示核心数据/流程步骤/方案对比/高能金句时点缀使用，实拍佐证事实仍以用户素材为主）：\n"
        "- mg:metric（数据指标卡，适合含具体数字/百分比/面积的句子）\n"
        "- mg:steps（步骤流程图，适合拆解 2~4 步流程/原理的句子）\n"
        "- mg:compare（双栏对比卡，适合前后对比/痛点对比的句子）\n"
        "- mg:quote（高亮金句卡，适合强观点总结句）\n\n"
        f"{task_prompt}\n"
        "请只输出严格合法的 JSON（不要 markdown 说明）：\n"
        "{\n"
        '  "shots": [\n'
        "    {\n"
        '      "asset_id": "从上面实拍素材库 asset_id 中选择，或使用 mg:metric / mg:steps / mg:compare / mg:quote",\n'
        '      "text": "该镜头的口播文案（口语化、自然简短）",\n'
        '      "title": "屏幕短标题（4~10字，不需要可留空）",\n'
        '      "effect": "zoom_in | zoom_out | kenburns | none",\n'
        '      "transition": "natural | dissolve | fade | slideleft | circleopen | zoomin | none",\n'
        '      "reason": "10字以内说明为何这样配画面"\n'
        "    }\n"
        "  ]\n"
        "}"
    )

    try:
        raw = providers.chat(
            [
                {"role": "system", "content": "你是资深短视频导演兼剪辑师，擅长根据画面内容做声画同步的分镜编排，只输出合法 JSON。"},
                {"role": "user", "content": prompt},
            ],
            override=override, temperature=0.5, max_tokens=2000, timeout=120, json_mode=True,
        )
    except Exception as e1:
        logger.warning("AI 导演 json_mode 调用失败，尝试降级重试: %s", e1)
        # 部分兼容接口不支持 response_format=json_object，降级不带 json_mode 重试一次
        try:
            raw = providers.chat(
                [
                    {"role": "system", "content": "你是资深短视频导演兼剪辑师，只输出合法 JSON 对象。"},
                    {"role": "user", "content": prompt},
                ],
                override=override, temperature=0.5, max_tokens=2000, timeout=120, json_mode=False,
            )
        except Exception as e2:
            logger.warning("AI 导演降级重试仍失败: %s", e2)
            return None

    data = _parse_json_obj(raw)
    raw_shots = (data or {}).get("shots")
    if not isinstance(raw_shots, list) or not raw_shots:
        return None

    from .motion_graphics import is_mg_asset

    by_id = {a.id: a for a in visual}
    used_ranges: dict[str, list[tuple[float, float]]] = defaultdict(list)
    shots: list[dict] = []
    for i, sh in enumerate(raw_shots):
        if not isinstance(sh, dict):
            continue
        text = str(sh.get("text") or "").strip()
        if not text:
            continue
        aid = str(sh.get("asset_id") or "").strip()
        trans = str(sh.get("transition") or "natural").strip()
        if trans not in VALID_TRANSITIONS:
            trans = "natural"
        if is_mg_asset(aid):
            shots.append({
                "asset_id": aid.lower(),
                "asset_start": 0.0,
                "text": text,
                "title": str(sh.get("title") or "").strip()[:20],
                "effect": "none",
                "transition": trans,
                "reason": str(sh.get("reason") or "代码动效信息图").strip()[:30],
            })
            continue
        a = by_id.get(aid) or visual[i % len(visual)]
        eff = str(sh.get("effect") or "").strip()
        if eff not in VALID_EFFECTS:
            eff = (getattr(a, "vision_meta", None) or {}).get("suggested_effect") or "kenburns"
        need = estimate_duration(text)
        start = 0.0
        if a.kind == "video" and a.duration > 0:
            start, _ = pick_segment_start(a, need, used_ranges[a.id])
            used_ranges[a.id].append((start, start + need))
        shots.append({
            "asset_id": a.id,
            "asset_start": start,
            "text": text,
            "title": str(sh.get("title") or "").strip()[:20],
            "effect": eff,
            "transition": trans,
            "reason": str(sh.get("reason") or "").strip()[:30],
        })
    if not shots:
        return None
    full_script = "\n".join(s["text"] for s in shots)
    return {"shots": shots, "script": full_script, "script_source": default_source}
