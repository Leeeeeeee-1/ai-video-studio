"""高阶短视频工作流路由：可视化审片台、自动 3D LUT 调色、语音诊断与修音预设、素材自然语言检索、代码动效库与 Suno 配乐提示词。"""
from __future__ import annotations

import time
from pathlib import Path

from fastapi import APIRouter, HTTPException
from fastapi.responses import FileResponse

from .. import audio_enhance, color_grade, matcher, motion_graphics, presets, providers, store
from ..store import abs_path, load_project, new_id, project_dir

router = APIRouter()


def _get_proj(pid: str):
    try:
        return load_project(pid)
    except ValueError:
        raise HTTPException(400, "无效的项目 ID")
    except FileNotFoundError:
        raise HTTPException(404, "项目不存在")


# ----------------------------- 1. 语音诊断与修音预设 -----------------------------

@router.get("/api/audio/presets")
def api_audio_presets():
    return {"presets": audio_enhance.list_voice_presets()}


@router.post("/api/projects/{pid}/audio/diagnose")
def api_diagnose_project_audio(pid: str, body: dict = None):
    """对指定音频素材或当前项目首段配音执行听感诊断，返回推荐修音预设。"""
    proj = _get_proj(pid)
    body = body or {}
    target_path: Path | None = None
    aid = (body.get("asset_id") or "").strip()
    if aid:
        a = next((x for x in proj.assets if x.id == aid), None)
        if a:
            target_path = abs_path(pid, a.path)
    if target_path is None:
        for s in proj.segments:
            if s.audio_path:
                p = abs_path(pid, s.audio_path)
                if p and p.exists():
                    target_path = p
                    break
    if target_path is None:
        for a in proj.assets:
            if a.kind == "audio" or (a.kind == "video" and a.has_audio):
                p = abs_path(pid, a.path)
                if p and p.exists():
                    target_path = p
                    break
    if target_path is None or not target_path.exists():
        return {
            "ok": True,
            "recommended_preset": "studio",
            "issues": [],
            "summary": "尚未检测到本地人声录音，默认使用「棚录近麦」修音预设。",
        }
    return audio_enhance.diagnose_audio(target_path)


# ----------------------------- 2. 代码动效（Motion Graphics） -----------------------------

@router.get("/api/motion-graphics")
def api_motion_graphics_list():
    return {"templates": motion_graphics.list_mg_templates()}


# ----------------------------- 3. 一键参考帧统一色调（自动 3D LUT） -----------------------------

@router.post("/api/projects/{pid}/color-match")
def api_set_color_match(pid: str, body: dict = None):
    """设置或取消全片自动统一色调的参考帧素材（渲染时自动为其他镜头生成 3D `.cube` LUT）。"""
    from .. import main as _main

    body = body or {}
    ref_id = str(body.get("ref_asset_id") or "").strip()
    strength = max(0.0, min(1.0, float(body.get("strength") if body.get("strength") is not None else 0.78)))
    with store.project_lock(pid):
        proj = _get_proj(pid)
        ref_name = ""
        if ref_id:
            asset = next((a for a in proj.assets if a.id == ref_id and a.kind in ("image", "video")), None)
            if not asset:
                raise HTTPException(404, "参考素材不存在")
            ref_name = asset.name
        new_settings = dict(proj.settings or {})
        if ref_id:
            new_settings["color_ref_asset_id"] = ref_id
            new_settings["color_match_strength"] = round(strength, 2)
        else:
            new_settings.pop("color_ref_asset_id", None)
        proj.settings = new_settings
        _main.save_project(proj)
    return {
        "ok": True,
        "ref_asset_id": ref_id,
        "ref_asset_name": ref_name,
        "strength": round(strength, 2),
    }


@router.get("/api/projects/{pid}/color-match/lut")
def api_download_color_lut(pid: str, src_asset_id: str, ref_asset_id: str = "", strength: float = 0.78):
    """生成并导出标准 3D `.cube` LUT 文件（可直接导入剪映 / 达芬奇 / Premiere）。"""
    proj = _get_proj(pid)
    rid = (ref_asset_id or str((proj.settings or {}).get("color_ref_asset_id") or "")).strip()
    if not rid:
        raise HTTPException(400, "请先指定参考色调素材")
    ref_a = next((a for a in proj.assets if a.id == rid and a.kind in ("image", "video")), None)
    src_a = next((a for a in proj.assets if a.id == src_asset_id and a.kind in ("image", "video")), None)
    if not ref_a or not src_a:
        raise HTTPException(404, "参考素材或源素材不存在")
    ref_p = abs_path(pid, ref_a.path)
    src_p = abs_path(pid, src_a.path)
    lut_dir = project_dir(pid) / "luts"
    cube = color_grade.build_cached_match_lut(
        ref_p, ref_a.kind, src_p, src_a.kind, lut_dir, strength=max(0.0, min(1.0, float(strength)))
    )
    if not cube or not cube.exists():
        raise HTTPException(400, "无法生成 LUT（参考与源素材不可相同或解码失败）")
    return FileResponse(str(cube), media_type="text/plain; charset=utf-8", filename=f"match_{src_a.id}.cube")


# ----------------------------- 4. 相机素材自然语言检索 -----------------------------

@router.get("/api/projects/{pid}/assets/search")
def api_search_assets(pid: str, q: str = ""):
    """按自然语言检索项目内所有素材（支持 IMG_xxxx 无语义文件名，检索视觉描述/标签/房间与视频高光时间段）。"""
    proj = _get_proj(pid)
    query = (q or "").strip()
    visual = [a for a in proj.assets if a.kind in ("image", "video")]
    if not query:
        return {"query": "", "results": [a.model_dump() for a in visual]}

    words = matcher._tokens(query)
    if not words:
        words = [query.lower()]
    sem = matcher._expand_semantic(words)

    scored = []
    for a in visual:
        sc, reason = matcher.score_asset(words, sem, a, raw_text=query)
        # 直接子串匹配加权（支持单字/短词如“猫”“海”“客厅”）
        blob = f"{a.name} {a.caption or ''} {a.room or ''} {' '.join(a.tags or [])}".lower()
        if query.lower() in blob:
            sc += 3.0
            reason = f"直接命中:{query}" if reason == "通用填充" else f"直接命中:{query}; {reason}"
        if sc > 0.65:
            hls = (a.analysis or {}).get("highlights") or []
            scored.append((sc, {
                "asset_id": a.id,
                "name": a.name,
                "kind": a.kind,
                "caption": a.caption or "",
                "room": a.room or "",
                "tags": a.tags or [],
                "score": round(sc, 2),
                "reason": reason,
                "thumb_url": f"/api/projects/{pid}/assets/{a.id}/thumb" if a.thumb else None,
                "highlights": hls[:3],
            }))
    scored.sort(key=lambda x: -x[0])
    return {"query": query, "count": len(scored), "results": [x[1] for x in scored]}


# ----------------------------- 5. Suno / AI 配乐情绪提示词生成器 -----------------------------

_SUNO_SCENE_PROFILES: dict[str, dict] = {
    "realestate": {
        "style": "Warm acoustic piano, soft cello, light fingerstyle guitar, airy ambient pad",
        "bpm": "84-92 BPM",
        "curve": "Gentle welcoming intro (0-5s) -> bright sunlit groove -> warm reassuring outro",
        "cn": "温暖通透的钢琴与原声吉他轻节奏，不抢人声，营造高端实景居住品质感",
    },
    "social": {
        "style": "Upbeat modern funk-pop, punchy bassline, crisp hi-hats, bright synth plucks",
        "bpm": "116-124 BPM",
        "curve": "Instant energetic hook drop (0-2s) -> tight rhythmic bounce -> snappy punchline ending",
        "cn": "高能轻快现代放克流行，前 2 秒直接抓耳，鼓点利落适合快节奏种草切镜",
    },
    "tech": {
        "style": "Minimalist electronic, subtle glitch percussion, clean arpeggiated synth, deep sub bass",
        "bpm": "104-112 BPM",
        "curve": "Crisp futuristic pulse -> steady analytical drive -> confident clean resolve",
        "cn": "极简未来感电子律动，干净克制且有科技高级感，突出专业实测与数据展示",
    },
    "vlog": {
        "style": "Lo-fi indie acoustic, warm Rhodes electric piano, soft brushed drums, nostalgic vinyl texture",
        "bpm": "88-96 BPM",
        "curve": "Breathing atmospheric opening -> cozy storytelling sway -> lingering emotional tail",
        "cn": "治愈系 Lo-fi 轻爵士与温暖电钢，保留呼吸感与情绪余韵，适合第一视角 Vlog",
    },
}


@router.post("/api/projects/{pid}/bgm/suno-prompt")
def api_generate_suno_prompt(pid: str, body: dict = None):
    """参考 Claude + Suno 工作流：结合项目文案、场景与节奏生成可直接粘贴到 Suno 的配乐提示词。"""
    proj = _get_proj(pid)
    body = body or {}
    scene = (body.get("scene") or (proj.settings or {}).get("scene") or "tech").strip().lower()
    mood_req = (body.get("mood") or "").strip()
    script_txt = (body.get("script") or proj.script or proj.topic or proj.name or "").strip()
    prof = _SUNO_SCENE_PROFILES.get(scene) or _SUNO_SCENE_PROFILES["tech"]

    style_prompt = (
        f"Instrumental background music for short-form narration video, NO vocals, "
        f"{prof['style']}, {prof['bpm']}, clean midrange space for voiceover, "
        f"structure: {prof['curve']}"
        + (f", mood emphasis: {mood_req}" if mood_req else "")
    )
    cn_summary = f"{prof['cn']}（建议速度 {prof['bpm']}，纯器乐无人声，中频留白方便人声闪避）"

    if providers.is_llm_ready() and script_txt:
        try:
            ai_prompt = providers.chat(
                [
                    {"role": "system", "content": "你是短视频声音导演，擅长把口播脚本情绪转化为精炼的英文 Suno 纯音乐风格提示词（50词以内，明确强调 Instrumental, no vocals）。"},
                    {"role": "user", "content": f"场景：{scene}\n额外风格偏好：{mood_req or '无'}\n口播文案：\n{script_txt[:500]}\n请只输出一行英文 Suno Style Prompt："},
                ],
                temperature=0.6,
                max_tokens=160,
                timeout=30,
            )
            cleaned = providers.strip_markdown(ai_prompt).strip().splitlines()[0].strip()
            if len(cleaned) >= 15:
                style_prompt = cleaned
        except Exception:
            pass

    return {
        "scene": scene,
        "bpm": prof["bpm"],
        "suno_prompt": style_prompt,
        "cn_guide": cn_summary,
    }


# ----------------------------- 6. 可视化审片台（Review Studio） -----------------------------

def _map_time_to_segment(timeline: list[dict], time_sec: float) -> tuple[str, int]:
    """根据成片时间戳自动定位对应的分镜 ID 与序号（1-based）。"""
    for idx, item in enumerate(timeline or []):
        c0 = float(item.get("clip_start") or 0.0)
        dur = float(item.get("duration") or 0.0)
        if c0 - 0.05 <= time_sec <= c0 + dur + 0.05:
            return str(item.get("id") or ""), idx + 1
    if timeline:
        last = timeline[-1]
        return str(last.get("id") or ""), len(timeline)
    return "", 0


@router.get("/api/projects/{pid}/review-notes")
def api_list_review_notes(pid: str):
    proj = _get_proj(pid)
    notes = (proj.settings or {}).get("review_notes") or []
    return {"notes": notes}


@router.post("/api/projects/{pid}/review-notes")
def api_add_review_note(pid: str, body: dict = None):
    """在审片台指定时间戳/画面框选区域添加修改批注，自动关联对应分镜。"""
    from .. import main as _main

    body = body or {}
    comment = str(body.get("comment") or "").strip()
    if not comment:
        raise HTTPException(400, "请输入修改意见")
    time_sec = max(0.0, round(float(body.get("time_sec") or 0.0), 2))
    category = str(body.get("category") or "visual").strip().lower()
    if category not in ("visual", "text", "pacing", "audio", "motion"):
        category = "visual"

    bbox = None
    raw_box = body.get("bbox")
    if isinstance(raw_box, dict):
        try:
            bx = max(0.0, min(1.0, float(raw_box.get("x", 0.0))))
            by = max(0.0, min(1.0, float(raw_box.get("y", 0.0))))
            bw = max(0.01, min(1.0 - bx, float(raw_box.get("w", 0.0))))
            bh = max(0.01, min(1.0 - by, float(raw_box.get("h", 0.0))))
            bbox = {"x": round(bx, 3), "y": round(by, 3), "w": round(bw, 3), "h": round(bh, 3)}
        except (TypeError, ValueError):
            bbox = None

    with store.project_lock(pid):
        proj = _get_proj(pid)
        timeline = (proj.settings or {}).get("timeline") or []
        seg_id, seg_idx = _map_time_to_segment(timeline, time_sec)
        note = {
            "id": new_id("rn"),
            "time_sec": time_sec,
            "segment_id": str(body.get("segment_id") or seg_id),
            "segment_index": seg_idx,
            "category": category,
            "bbox": bbox,
            "comment": comment[:300],
            "created_at": round(time.time(), 2),
        }
        notes = list((proj.settings or {}).get("review_notes") or [])
        notes.append(note)
        notes.sort(key=lambda x: float(x.get("time_sec") or 0.0))
        proj.settings = {**(proj.settings or {}), "review_notes": notes}
        _main.save_project(proj)
    return {"note": note, "notes": notes}


@router.delete("/api/projects/{pid}/review-notes/{note_id}")
def api_delete_review_note(pid: str, note_id: str):
    from .. import main as _main

    with store.project_lock(pid):
        proj = _get_proj(pid)
        notes = list((proj.settings or {}).get("review_notes") or [])
        new_notes = [n for n in notes if n.get("id") != note_id]
        if len(new_notes) == len(notes):
            raise HTTPException(404, "审片批注不存在")
        proj.settings = {**(proj.settings or {}), "review_notes": new_notes}
        _main.save_project(proj)
    return {"ok": True, "notes": new_notes}


@router.post("/api/projects/{pid}/review-notes/checklist")
def api_export_review_checklist(pid: str):
    """将审片台全部时间戳打点与画面框选意见整理为结构化修改清单（Markdown + JSON）。"""
    proj = _get_proj(pid)
    notes = list((proj.settings or {}).get("review_notes") or [])
    cat_label = {"visual": "画面", "text": "字幕/文案", "pacing": "节奏/时长", "audio": "配音/音乐", "motion": "运镜/动效"}
    lines = [f"# 审片修改清单 · {proj.name}（共 {len(notes)} 项）", ""]
    for i, n in enumerate(notes, 1):
        ts = float(n.get("time_sec") or 0.0)
        mm, ss = divmod(ts, 60.0)
        t_str = f"{int(mm):02d}:{ss:04.1f}"
        seg_hint = f"镜 {n['segment_index']}" if n.get("segment_index") else "全局"
        box_hint = ""
        if isinstance(n.get("bbox"), dict):
            b = n["bbox"]
            box_hint = f" [框选区域 x={int(b['x']*100)}% y={int(b['y']*100)}% w={int(b['w']*100)}% h={int(b['h']*100)}%]"
        lines.append(f"{i}. **[{t_str} · {seg_hint} · {cat_label.get(n.get('category'), '画面')}]**{box_hint}：{n.get('comment', '')}")
    return {"count": len(notes), "markdown": "\n".join(lines), "notes": notes}
