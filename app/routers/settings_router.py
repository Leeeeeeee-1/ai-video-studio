"""设置管理与多引擎连通性诊断路由。"""
from __future__ import annotations

import json
from pathlib import Path

from fastapi import APIRouter, HTTPException
from fastapi.responses import FileResponse

from .. import bgm, providers, render, tts
from ..config import load_settings, save_settings
from ..store import audio_dir, new_id

router = APIRouter()

SECRET_FIELDS: dict[str, list[str]] = {
    "llm": ["api_key"],
    "vision": ["api_key"],
    "tts": [
        "openai_api_key", "azure_key", "minimax_key", "elevenlabs_key",
        "siliconflow_key", "fish_key", "mimo_key",
    ],
    "stock": ["pexels_key", "pixabay_key"],
    "avatar": ["api_key"],
}


def mask_settings(s: dict) -> dict:
    out = json.loads(json.dumps(s))
    for sect, keys in SECRET_FIELDS.items():
        for k in keys:
            if out.get(sect, {}).get(k):
                out[sect][k] = "***"
    return out


@router.get("/api/settings")
def api_get_settings():
    s = load_settings()
    out = mask_settings(s)
    llm_ready = providers.is_llm_ready()
    out["has_llm"] = llm_ready
    out["llm_providers"] = providers.list_providers()
    out["engine_status"] = {
        "llm_configured": llm_ready,
        "vision_configured": providers.is_vision_ready(),
        "tts_engine": s["tts"].get("engine", "edge"),
        "avatar_provider": (s.get("avatar") or {}).get("provider", "local_3d"),
        "font": bool(render.FONT_PATH),
        "ffmpeg": bool(render.FF),
        "voices": len(tts.VOICES),
        "stock_configured": bool(s["stock"].get("pexels_key") or s["stock"].get("pixabay_key")),
        "bgm_count": len(bgm.list_tracks()),
    }
    return out


@router.post("/api/settings")
def api_save_settings(patch: dict):
    for sect, keys in SECRET_FIELDS.items():
        for k in keys:
            if (patch.get(sect) or {}).get(k) == "***":
                patch[sect].pop(k, None)
    new = save_settings(patch)
    return mask_settings(new)


@router.post("/api/settings/test-llm")
def api_test_llm(body: dict = None):
    """测试大模型连通性（可传临时覆盖，不保存）。"""
    body = body or {}
    override = {k: body.get(k) for k in ("provider", "base_url", "api_key", "model") if body.get(k)}
    if override.get("api_key") == "***":
        override.pop("api_key", None)
    return providers.test_connection(override or None)


@router.post("/api/settings/test-tts")
def api_test_tts(body: dict = None):
    """试听当前 TTS 引擎（含多厂商，支持传入临时配置覆盖）。"""
    body = body or {}
    text = (body.get("text") or "您好，这是配音测试。").strip()[:80]
    voice = body.get("voice") or "zh-CN-XiaoxiaoNeural"
    rate = body.get("rate") or "+0%"
    engine = body.get("engine")
    cfg_override = body.get("tts") if isinstance(body.get("tts"), dict) else None
    d = audio_dir("_tts_test")
    try:
        r = tts.synthesize_segment(text, voice, rate, d, new_id("t"), engine=engine, cfg_override=cfg_override)
        try:
            files = sorted(d.glob("*"), key=lambda f: f.stat().st_mtime, reverse=True)
            for f in files[10:]:
                f.unlink(missing_ok=True)
        except Exception:
            pass
        return {"ok": True, "duration": r["duration"], "audio_url": f"/api/tts-test/{Path(r['audio_path']).name}"}
    except Exception as e:
        return {"ok": False, "error": str(e)[:300]}


@router.post("/api/settings/test")
def api_test_all_engines(body: dict = None):
    """一站式环境与多引擎健康自检（FFmpeg / 字体 / 配乐 / LLM / TTS）。"""
    body = body or {}
    target = (body.get("target") or "runtime").strip().lower()
    s = load_settings()
    checks = {
        "ffmpeg": bool(render.FF),
        "font": bool(render.FONT_PATH),
        "bgm_tracks": len(bgm.list_tracks()),
        "llm_configured": providers.is_llm_ready(),
        "vision_configured": providers.is_vision_ready(),
        "avatar_provider": (s.get("avatar") or {}).get("provider", "local_3d"),
    }
    if target in ("llm", "all") and checks["llm_configured"]:
        checks["llm_ping"] = providers.test_connection()
    if target in ("tts", "all"):
        checks["tts_ping"] = api_test_tts(body)
    ok = bool(checks["ffmpeg"] and checks["bgm_tracks"] >= 1)
    return {"ok": ok, "checks": checks}


@router.get("/api/tts-test/{name}")
def api_tts_test_file(name: str):
    p = audio_dir("_tts_test") / Path(name).name
    if not p.exists():
        raise HTTPException(404)
    return FileResponse(p)
