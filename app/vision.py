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


def describe_asset(path: Path, kind: str, duration: float = 0.0,
                   override: dict | None = None) -> dict | None:
    """调用视觉 API 识别单个图片/视频的画面内容。未配置视觉模型或失败返回 None。"""
    if kind not in ("image", "video") or not path or not path.exists():
        return None
    if not providers.is_vision_ready(override):
        return None
    try:
        if kind == "image":
            frames = [_encode_image_b64(path, max_side=768)]
        else:
            frames = _extract_video_frames_b64(path, duration, count=3)
        if not frames:
            return None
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
            return {"caption": caption, "tags": [], "mood": "", "suggested_effect": "kenburns"} if caption else None
        caption = str(data.get("caption") or "").strip()[:120]
        tags = [str(t).strip() for t in (data.get("tags") or []) if str(t).strip()][:8]
        mood = str(data.get("mood") or "").strip()[:20]
        eff = str(data.get("suggested_effect") or "kenburns").strip()
        if eff not in VALID_EFFECTS:
            eff = "kenburns"
        if not caption:
            return None
        return {"caption": caption, "tags": tags, "mood": mood, "suggested_effect": eff}
    except Exception as e:
        logger.warning("视觉识别失败(%s): %s", path.name, e)
        return None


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
        f"可用素材库（共 {len(asset_catalog)} 个）：\n{catalog_json}\n\n"
        f"{task_prompt}\n"
        "请只输出严格合法的 JSON（不要 markdown 说明）：\n"
        "{\n"
        '  "shots": [\n'
        "    {\n"
        '      "asset_id": "必须从上面素材库的 asset_id 中选择",\n'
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
        a = by_id.get(aid) or visual[i % len(visual)]
        eff = str(sh.get("effect") or "").strip()
        if eff not in VALID_EFFECTS:
            eff = (getattr(a, "vision_meta", None) or {}).get("suggested_effect") or "kenburns"
        trans = str(sh.get("transition") or "natural").strip()
        if trans not in VALID_TRANSITIONS:
            trans = "natural"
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
