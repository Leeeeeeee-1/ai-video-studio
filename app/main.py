"""FastAPI 服务：项目/素材/文案/配音/分镜/模板/渲染 API + 静态工作台。"""
from __future__ import annotations

import asyncio
import concurrent.futures
import hashlib
import hmac
import json
import logging
import os
import re
import threading
import time
from pathlib import Path

from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from . import analyzer, avatar_3d, bgm, cancel, presets, providers, realestate, render, replicator, script_gen, stock, store, tts, vision, voice_clone
from .config import DATA_DIR, STATIC_DIR, load_settings, save_settings
from .models import (GenerateScriptRequest, Project, RenderRequest, ScriptSegment,
                     UpdateProjectRequest)
from .ffmpeg_utils import probe_media
from .store import (abs_path, asset_dir, audio_dir, create_project, delete_project, list_projects, load_project, new_id, project_dir, save_project)
from .themes import get_theme, list_themes

logger = logging.getLogger("video_studio")
app = FastAPI(title="视频制作工作台", version="1.0.0")


@app.middleware("http")
async def _optional_access_token_auth(request: Request, call_next):
    """可选访问令牌鉴权：仅在设置 STUDIO_ACCESS_TOKEN 环境变量时对 /api/* 生效。"""
    expected = (os.environ.get("STUDIO_ACCESS_TOKEN") or "").strip()
    if expected and request.url.path.startswith("/api/"):
        auth = request.headers.get("authorization") or ""
        provided = ""
        if auth.lower().startswith("bearer "):
            provided = auth[7:].strip()
        if not provided:
            provided = (request.headers.get("x-api-key") or request.query_params.get("token") or "").strip()
        if not provided or not hmac.compare_digest(provided, expected):
            return JSONResponse({"detail": "未授权：请提供有效的访问令牌"}, status_code=401)
    return await call_next(request)


# 全局渲染任务表：{job_id: {status, progress, stage, detail, logs, result, error, project_id}}
JOBS: dict[str, dict] = {}
JOBS_LOCK = threading.Lock()  # 保护 JOBS 的增删与遍历（任务线程与请求线程并发访问）


# ----------------------------- 通用 -----------------------------

def _get(pid: str) -> Project:
    try:
        return load_project(pid)
    except ValueError:
        raise HTTPException(400, "无效的项目 ID")
    except FileNotFoundError:
        raise HTTPException(404, "项目不存在")


async def _save_upload_stream(uf: UploadFile, dst: Path, chunk_size: int = 1 << 20,
                              max_bytes: int = 500 * 1024 * 1024) -> int:
    """分块流式写入上传文件并限制最大体积，避免大视频一次性读入内存导致 OOM。"""
    written = 0
    try:
        with open(dst, "wb") as f:
            while True:
                chunk = await uf.read(chunk_size)
                if not chunk:
                    break
                written += len(chunk)
                if max_bytes and written > max_bytes:
                    raise HTTPException(413, f"文件过大，最大支持 {max_bytes // (1024 * 1024)} MB")
                f.write(chunk)
    except Exception:
        dst.unlink(missing_ok=True)
        raise
    return written


def _extract_docx_text(raw: bytes) -> str:
    """用标准库 zipfile + ElementTree 提取 .docx 段落纯文本（无需额外依赖）。"""
    import io
    import xml.etree.ElementTree as ET
    import zipfile

    with zipfile.ZipFile(io.BytesIO(raw)) as zf:
        if "word/document.xml" not in zf.namelist():
            raise ValueError("无效的 docx 文件")
        info = zf.getinfo("word/document.xml")
        if info.file_size > 20 * 1024 * 1024:
            raise ValueError("docx 正文内容过大")
        xml_bytes = zf.read("word/document.xml")
    root = ET.fromstring(xml_bytes)
    ns = {"w": "http://schemas.openxmlformats.org/wordprocessingml/2006/main"}
    paras: list[str] = []
    for p in root.findall(".//w:p", ns):
        texts = [t.text for t in p.findall(".//w:t", ns) if t.text]
        line = "".join(texts).strip()
        if line:
            paras.append(line)
    return "\n".join(paras)


@app.post("/api/extract-text")
async def api_extract_text(file: UploadFile = File(...)):
    """解析上传的文字介绍文件（.txt / .md / .docx），返回纯文本。"""
    name = file.filename or "intro.txt"
    ext = Path(name).suffix.lower()
    if ext not in (".txt", ".md", ".docx"):
        raise HTTPException(400, "仅支持 .txt / .md / .docx 文字文件")
    max_bytes = 5 * 1024 * 1024
    raw = await file.read(max_bytes + 1)
    if len(raw) > max_bytes:
        raise HTTPException(413, "文字文件过大，最大支持 5 MB")
    try:
        if ext == ".docx":
            text = _extract_docx_text(raw)
        else:
            for enc in ("utf-8-sig", "utf-8", "gb18030"):
                try:
                    text = raw.decode(enc)
                    break
                except UnicodeDecodeError:
                    continue
            else:
                text = raw.decode("utf-8", errors="replace")
    except Exception as e:
        raise HTTPException(400, f"文件解析失败：{e}")
    return {"text": text.strip(), "name": name}


def _proj_out(proj: Project) -> dict:
    d = proj.model_dump()
    # 给前端补充绝对可访问的 URL
    for a in d.get("assets", []):
        a["thumb_url"] = f"/api/projects/{proj.id}/assets/{a['id']}/thumb" if a.get("thumb") else None
        a["file_url"] = f"/api/projects/{proj.id}/assets/{a['id']}/file"
    # 解析后的主题（合并预设 + 用户覆盖），前端据此显示画幅等
    resolved = get_theme(proj.theme_id, proj.theme)
    d["theme_resolved"] = resolved.model_dump()
    d["voice_list"] = tts.VOICES + voice_clone.as_voice_options()
    active = _active_job_for(proj.id)
    d["active_job_id"] = active["job_id"] if active else None
    return d


# ----------------------------- 设置 -----------------------------

_SECRET_FIELDS = {
    "llm": ["api_key"],
    "vision": ["api_key"],
    "tts": ["openai_api_key", "azure_key", "minimax_key", "elevenlabs_key", "siliconflow_key", "fish_key", "mimo_key"],
    "stock": ["pexels_key", "pixabay_key"],
}


def _mask_settings(s: dict) -> dict:
    out = json.loads(json.dumps(s))
    for sect, keys in _SECRET_FIELDS.items():
        for k in keys:
            if out.get(sect, {}).get(k):
                out[sect][k] = "***"
    return out


@app.get("/api/settings")
def api_get_settings():
    s = load_settings()
    out = _mask_settings(s)
    llm_ready = providers.is_llm_ready()
    out["has_llm"] = llm_ready
    out["llm_providers"] = providers.list_providers()
    out["engine_status"] = {
        "llm_configured": llm_ready,
        "vision_configured": providers.is_vision_ready(),
        "tts_engine": s["tts"].get("engine", "edge"),
        "font": bool(render.FONT_PATH),
        "ffmpeg": bool(render.FF),
        "voices": len(tts.VOICES),
        "stock_configured": bool(s["stock"].get("pexels_key") or s["stock"].get("pixabay_key")),
        "bgm_count": len(bgm.list_tracks()),
    }
    return out


@app.post("/api/settings")
def api_save_settings(patch: dict):
    # 保留脱敏占位不被覆盖
    for sect, keys in _SECRET_FIELDS.items():
        for k in keys:
            if (patch.get(sect) or {}).get(k) == "***":
                patch[sect].pop(k, None)
    new = save_settings(patch)
    return _mask_settings(new)


@app.post("/api/settings/test-llm")
def api_test_llm(body: dict = None):
    """测试大模型连通性（可传临时覆盖，不保存）。"""
    body = body or {}
    override = {k: body.get(k) for k in ("provider", "base_url", "api_key", "model") if body.get(k)}
    if override.get("api_key") == "***":
        override.pop("api_key", None)
    return providers.test_connection(override or None)


@app.post("/api/settings/test-tts")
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
        # 只保留最近 10 个试听文件
        try:
            files = sorted(d.glob("*"), key=lambda f: f.stat().st_mtime, reverse=True)
            for f in files[10:]:
                f.unlink(missing_ok=True)
        except Exception:
            pass
        return {"ok": True, "duration": r["duration"], "audio_url": f"/api/tts-test/{Path(r['audio_path']).name}"}
    except Exception as e:
        return {"ok": False, "error": str(e)[:300]}


@app.get("/api/tts-test/{name}")
def api_tts_test_file(name: str):
    p = audio_dir("_tts_test") / Path(name).name
    if not p.exists():
        raise HTTPException(404)
    return FileResponse(p)


# ----------------------------- 内置 BGM / 在线素材 -----------------------------

@app.get("/api/bgm")
def api_bgm_list():
    return {"tracks": bgm.list_tracks()}


@app.get("/api/bgm/resolve")
def api_bgm_resolve(track: str = "auto", scene: str = ""):
    p = bgm.resolve_track(track, scene=scene)
    if not p:
        raise HTTPException(404, "暂无内置 BGM")
    return {"name": p.name, "url": f"/api/bgm/{p.name}"}


@app.get("/api/bgm/{name}")
def api_bgm_file(name: str):
    p = bgm.BGM_DIR / Path(name).name
    if not p.exists():
        raise HTTPException(404)
    return FileResponse(p, media_type="audio/mpeg")


@app.get("/api/stock/search")
def api_stock_search(q: str, orientation: str = "landscape"):
    try:
        items = stock.search_stock(q, orientation=orientation, per_page=9)
        return {"items": items, "count": len(items)}
    except Exception as e:
        raise HTTPException(400, str(e))


@app.post("/api/projects/{pid}/stock/add")
def api_stock_add(pid: str, body: dict = None):
    """把在线素材加入项目（按搜索结果 URL 下载并分析）。"""
    from .store import probe_and_import
    _get(pid)
    body = body or {}
    items = body.get("items") or ([body["item"]] if body.get("item") else [])
    if not items:
        raise HTTPException(400, "缺少素材信息")
    # 下载放在锁外，避免长时间占用项目锁；落库在锁内
    downloaded = []
    try:
        for it in items:
            tmp = None
            try:
                tmp = stock.download_to_project(pid, it)
                asset = probe_and_import(pid, tmp, f"在线_{it.get('query', '素材')}_{it.get('id', '')}.mp4")
                asset.tags = list(dict.fromkeys((asset.tags or []) + ["在线素材"]))
                if asset.kind == "video":
                    try:
                        asset.analysis = analyzer.analyze_video(abs_path(pid, asset.path))
                    except Exception:
                        pass
                downloaded.append(asset)
            except Exception as e:
                raise HTTPException(400, f"下载失败: {e}")
            finally:
                if tmp is not None:
                    try:
                        tmp.unlink(missing_ok=True)
                    except Exception:
                        pass
        with store.project_lock(pid):
            proj = _get(pid)
            proj.assets.extend(downloaded)
            save_project(proj)
    except Exception:
        for a in downloaded:
            store.cleanup_asset_files(pid, a)
        raise
    return {"assets": [a.model_dump() for a in downloaded]}


# ----------------------------- 主题/声音 -----------------------------

@app.get("/api/themes")
def api_themes():
    return {"themes": list_themes()}


@app.get("/api/presets")
def api_presets():
    return {"presets": presets.list_presets()}


@app.get("/api/templates")
def api_templates(scene: str = ""):
    return {"templates": presets.list_templates(scene)}


# ----------------------------- 真人 3D 数字人 -----------------------------

@app.get("/api/avatars")
def api_list_avatars():
    return {"avatars": avatar_3d.list_avatars()}


@app.post("/api/avatars/create")
async def api_create_avatar(file: UploadFile = File(...), name: str = Form("我的 3D 数字人")):
    ext = Path(file.filename or "photo.jpg").suffix.lower() or ".jpg"
    if ext not in (".jpg", ".jpeg", ".png", ".webp", ".bmp", ".heic", ".heif"):
        raise HTTPException(400, "请上传常见图片格式（jpg / png / webp）")
    raw = await file.read(15 * 1024 * 1024 + 1)
    if len(raw) > 15 * 1024 * 1024:
        raise HTTPException(413, "人像图片不能超过 15 MB")
    tmp = avatar_3d.AVATARS_DIR / f"_upload_{new_id('av')}{ext}"
    avatar_3d.AVATARS_DIR.mkdir(parents=True, exist_ok=True)
    tmp.write_bytes(raw)
    try:
        item = avatar_3d.create_3d_avatar_from_photo(tmp, name=name)
        return {"avatar": item}
    except Exception as e:
        raise HTTPException(400, f"3D 数字人创建失败：{e}")
    finally:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass


@app.get("/api/avatars/{aid}/thumb")
def api_avatar_thumb(aid: str):
    if "/" in aid or "\\" in aid or ".." in aid:
        raise HTTPException(400, "非法数字人 ID")
    p = avatar_3d.AVATARS_DIR / aid / "thumb.jpg"
    if not p.exists():
        p = avatar_3d.AVATARS_DIR / aid / "source.png"
    if not p.exists():
        raise HTTPException(404, "数字人缩略图不存在")
    return FileResponse(str(p))


@app.get("/api/avatars/{aid}/preview")
def api_avatar_preview(aid: str):
    if "/" in aid or "\\" in aid or ".." in aid:
        raise HTTPException(400, "非法数字人 ID")
    p = avatar_3d.AVATARS_DIR / aid / "preview.webp"
    if not p.exists():
        p = avatar_3d.AVATARS_DIR / aid / "preview.png"
    if not p.exists():
        p = avatar_3d.AVATARS_DIR / aid / "source.png"
    if not p.exists():
        raise HTTPException(404, "数字人预览不存在")
    return FileResponse(str(p))


@app.delete("/api/avatars/{aid}")
def api_delete_avatar(aid: str):
    if "/" in aid or "\\" in aid or ".." in aid:
        raise HTTPException(400, "非法数字人 ID")
    if not avatar_3d.delete_avatar(aid):
        raise HTTPException(404, "数字人不存在")
    return {"ok": True}


# ----------------------------- 一键复刻参考视频 -----------------------------

@app.post("/api/projects/{pid}/replicate/analyze")
async def api_replicate_analyze(pid: str, file: UploadFile = File(...)):
    _get(pid)
    ext = Path(file.filename or "ref.mp4").suffix.lower() or ".mp4"
    if ext not in (".mp4", ".mov", ".mkv", ".webm", ".m4v", ".avi"):
        raise HTTPException(400, "请上传常见视频格式（mp4 / mov / webm / mkv）")
    ref_dir = replicator.reference_dir(pid)
    dst = ref_dir / f"reference{ext}"
    max_bytes = 300 * 1024 * 1024
    written = 0
    with open(dst, "wb") as out:
        while True:
            chunk = await file.read(1024 * 1024)
            if not chunk:
                break
            written += len(chunk)
            if written > max_bytes:
                out.close()
                dst.unlink(missing_ok=True)
                raise HTTPException(413, "参考视频不能超过 300 MB")
            out.write(chunk)
    try:
        blueprint = replicator.analyze_reference_video(pid, dst, filename=file.filename or dst.name)
    except Exception as e:
        raise HTTPException(400, f"参考视频分析失败：{e}")
    with store.project_lock(pid):
        proj = _get(pid)
        proj.settings = {**(proj.settings or {}), "reference": blueprint}
        save_project(proj)
    return {"blueprint": blueprint}


@app.get("/api/projects/{pid}/reference/thumbs/{name}")
def api_reference_thumb(pid: str, name: str):
    if "/" in name or "\\" in name or ".." in name:
        raise HTTPException(400, "非法文件名")
    p = replicator.reference_dir(pid) / "thumbs" / name
    if not p.exists():
        raise HTTPException(404, "缩略图不存在")
    return FileResponse(str(p))


@app.post("/api/projects/{pid}/replicate/apply")
def api_replicate_apply(pid: str, body: dict = None):
    body = body or {}
    proj = _get(pid)
    blueprint = (proj.settings or {}).get("reference")
    if not blueprint:
        raise HTTPException(400, "请先上传并分析一条参考视频")
    visual = [a for a in proj.assets if a.kind in ("video", "image")]
    if not visual:
        raise HTTPException(400, "请先在第 1 步上传你自己的图片或视频素材，用于替换参考视频画面")
    topic = (body.get("topic") or proj.topic or "").strip()
    custom_script = (body.get("script") or "").strip()
    try:
        res = replicator.build_replicated_storyboard(pid, blueprint, visual, topic=topic, custom_script=custom_script)
    except Exception as e:
        raise HTTPException(400, str(e))
    rec = res.get("recommended") or {}
    with store.project_lock(pid):
        fresh = _get(pid)
        if topic:
            fresh.topic = topic
        fresh.script = res["script"]
        fresh.ai_script_source = res["script_source"]
        if rec.get("theme_id"):
            fresh.theme_id = rec["theme_id"]
        if rec.get("voice_rate"):
            fresh.voice_rate = rec["voice_rate"]
        fresh.settings = {**(fresh.settings or {}), "scene": rec.get("scene") or ""}
        save_project(fresh)
    return res


@app.get("/api/voices")
def api_voices():
    return {"voices": tts.VOICES + voice_clone.as_voice_options(),
            "clone_providers": voice_clone.PROVIDERS}


@app.get("/api/voices/cloned")
def api_cloned_voices():
    return {"voices": voice_clone.as_voice_options(), "providers": voice_clone.PROVIDERS}


def _clone_voice_sync(raw: Path, provider: str, name: str, text: str) -> dict:
    from .ffmpeg_utils import probe_media, run as ff_run
    from .config import ffmpeg_exe
    wav = raw.with_suffix(".wav")
    try:
        # 统一转成 16k 单声道 wav：兼容浏览器录音 webm / m4a 等，且是克隆 API 都接受的格式
        r = ff_run([ffmpeg_exe(), "-hide_banner", "-loglevel", "error", "-y", "-i", str(raw),
                    "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le", str(wav)], timeout=120)
        if r.returncode != 0 or not wav.exists() or wav.stat().st_size < 1000:
            raise HTTPException(400, "音频无法识别，请换一段 mp3 / wav / m4a 录音")
        info = probe_media(wav)
        if float(info.get("duration") or 0) < 3:
            raise HTTPException(400, "录音太短，请至少录制 3 秒以上（建议 10~30 秒）")
        rec = voice_clone.clone_voice(provider, name, wav, text)
        return {"ok": True, "voice": rec, "duration": info.get("duration")}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(400, str(e))
    finally:
        for f in (raw, wav):
            try:
                f.unlink(missing_ok=True)
            except Exception:
                pass


@app.post("/api/voices/clone")
async def api_clone_voice(file: UploadFile = File(...), name: str = Form("我的音色"),
                          provider: str = Form("fish"), text: str = Form("")):
    """上传一段人声录音（或浏览器录音 webm），克隆成自定义音色（Fish Audio / ElevenLabs / MiMo）。"""
    ext = Path(file.filename or "sample.mp3").suffix.lower() or ".mp3"
    if ext not in (".mp3", ".wav", ".m4a", ".aac", ".flac", ".ogg", ".webm"):
        raise HTTPException(400, "请上传 mp3 / wav / m4a / webm 等音频文件")
    d = DATA_DIR / "voice_samples"
    d.mkdir(parents=True, exist_ok=True)
    raw = d / f"{new_id('vc')}{ext}"
    await _save_upload_stream(file, raw, max_bytes=50 * 1024 * 1024)
    return await asyncio.to_thread(_clone_voice_sync, raw, provider, name, text)


@app.delete("/api/voices/cloned/{vid:path}")
def api_delete_cloned_voice(vid: str):
    if not voice_clone.delete_voice(vid):
        raise HTTPException(404, "克隆音色不存在")
    return {"ok": True}


# ----------------------------- 项目 -----------------------------

@app.get("/api/projects")
def api_projects():
    return {"projects": list_projects()}


@app.post("/api/projects")
def api_create_project(body: dict = None):
    body = body or {}
    p = create_project(body.get("name") or "未命名项目")
    return _proj_out(p)


@app.get("/api/projects/{pid}")
def api_get_project(pid: str):
    proj = _get(pid)
    # 惰性清理：历史遗留的孤儿配音文件（不在任何分镜引用中）。
    # 注意：任务进行中时不能清理——后台 TTS 刚生成的新 wav 尚未写入 segments，
    # 此时按旧 segments 清理会误删。只在没有进行中任务时执行。
    try:
        if not _active_job_for(pid):
            with store.project_lock(pid):
                _cleanup_orphan_audio(pid, _get(pid).segments, force=True)
    except Exception as e:
        logger.warning("获取项目时清理孤儿配音失败(%s): %s", pid, e)
    return _proj_out(proj)


@app.patch("/api/projects/{pid}")
def api_update_project(pid: str, req: UpdateProjectRequest):
    with store.project_lock(pid):
        proj = _get(pid)
        old_script = proj.script
        data = req.model_dump(exclude_none=True)
        for k in ("name", "topic", "script", "voice", "voice_rate", "avatar"):
            if k in data:
                setattr(proj, k, data[k])
        if "settings" in data and isinstance(data["settings"], dict):
            proj.settings = {**(proj.settings or {}), **data["settings"]}
        if "theme_id" in data and data["theme_id"] != proj.theme_id:
            # 切换主题预设：清空旧主题的视觉覆盖（保留文案/音乐/数字人开关等用户内容）
            from .themes import reset_visual_override
            proj.theme_id = data["theme_id"]
            proj.theme = reset_visual_override(proj.theme)
        if "theme" in data:
            from .themes import clean_override
            # 仅保存用户覆盖字段（主题预设的配色等不复制），切主题时自动跟随新预设
            merged_theme = clean_override({**(proj.theme or {}), **data["theme"]})
            bgm_val = merged_theme.get("bgm")
            if bgm_val and bgm_val not in ("random", "auto", "none") and not str(bgm_val).startswith("output"):
                if abs_path(pid, str(bgm_val)) is None:
                    merged_theme.pop("bgm", None)
            proj.theme = merged_theme
        if "segments" in data:
            old = {s.id: s for s in proj.segments}
            new_segs = []
            for s in data["segments"]:
                sid = s.get("id") or new_id("s")
                prev = old.get(sid)
                base = prev.model_dump() if prev else {}
                base.update(s)
                if base.get("audio_path") and abs_path(pid, base["audio_path"]) is None:
                    base["audio_path"] = None
                base["id"] = sid
                base.setdefault("text", "")
                new_segs.append(ScriptSegment(**base))
            proj.segments = new_segs
            _cleanup_orphan_audio(pid, new_segs)
        elif "script" in data and data["script"] != old_script:
            # 保护历史成片字幕：旧项目首次编辑草稿时，先把已有成片的 SRT 冻结到 output_srt 快照
            if proj.output and not proj.output_srt and proj.segments:
                proj.output_srt = _build_srt_text(proj.segments, (proj.settings or {}).get("timeline"))
            # 文案变了：清空既有分镜，等下一次生成/渲染重新拆句
            proj.segments = []
            proj.settings = {k: v for k, v in (proj.settings or {}).items() if k not in ("timeline", "variants")}
            _cleanup_orphan_audio(pid, [])
        save_project(proj)
        return _proj_out(proj)


@app.delete("/api/projects/{pid}")
def api_delete_project(pid: str):
    _get(pid)
    # 若项目存在进行中的渲染/混剪任务，先发取消信号避免后台线程写回已删目录
    with JOBS_LOCK:
        for j in JOBS.values():
            if j.get("project_id") == pid and j.get("status") in ("queued", "running"):
                j["cancel_requested"] = True
                ev = j.get("_cancel_event")
                if ev is not None:
                    ev.set()
    delete_project(pid)
    return {"ok": True}


# ----------------------------- 素材 -----------------------------

def _process_uploaded_assets(pid: str, staged: list[tuple[str, Path]]) -> tuple[list[dict], list[dict]]:
    """在工作线程中执行 ffmpeg 探测、缩略图与视频分析（不阻塞事件循环），完成后锁内写回项目。"""
    imported = []
    failed: list[dict] = []
    for name, tmp in staged:
        try:
            asset = store.probe_and_import(pid, tmp, name)
            if asset.kind == "video":
                try:
                    asset.analysis = analyzer.analyze_video(abs_path(pid, asset.path))
                except Exception as e:
                    logger.warning("上传后视频分析失败(%s/%s): %s", pid, asset.id, e)
            elif asset.kind == "audio":
                try:
                    asset.analysis = {"duration": probe_media(abs_path(pid, asset.path)).get("duration", 0)}
                except Exception as e:
                    logger.warning("上传后音频探测失败(%s/%s): %s", pid, asset.id, e)
            asset.tags = analyzer.auto_tag_asset(asset)
            # 若已配置视觉模型，上传时自动识别画面内容（失败记录日志，不影响上传）
            if asset.kind in ("image", "video") and providers.is_vision_ready():
                try:
                    vres = vision.describe_asset(abs_path(pid, asset.path), asset.kind, asset.duration)
                    if vres:
                        asset.caption = vres.get("caption", "")
                        asset.vision_meta = vres
                        if vres.get("tags"):
                            asset.tags = list(dict.fromkeys((asset.tags or []) + vres["tags"]))
                except Exception as e:
                    logger.warning("上传后视觉识别失败(%s/%s): %s", pid, asset.id, e)
            imported.append(asset)
        except Exception as e:
            failed.append({"name": name, "error": str(e)[:200]})
        finally:
            tmp.unlink(missing_ok=True)
    added: list[dict] = []
    if imported:
        with store.project_lock(pid):
            proj = _get(pid)
            proj.assets.extend(imported)
            save_project(proj)
        for asset in imported:
            a = asset.model_dump()
            a["thumb_url"] = f"/api/projects/{pid}/assets/{a['id']}/thumb" if a.get("thumb") else None
            a["file_url"] = f"/api/projects/{pid}/assets/{a['id']}/file"
            added.append(a)
    return added, failed


@app.post("/api/projects/{pid}/assets")
async def api_upload_assets(pid: str, files: list[UploadFile] = File(...)):
    _get(pid)
    adir = asset_dir(pid)
    staged: list[tuple[str, Path]] = []
    failed: list[dict] = []
    for uf in files:
        name = uf.filename or "upload.bin"
        kind = store.guess_kind(name)
        if not kind:
            failed.append({"name": name, "error": "不支持的文件类型（支持 jpg/png/heic/mp4/mp3 等）"})
            continue
        tmp = adir / f"tmp_{new_id()}_{Path(name).suffix}"
        try:
            await _save_upload_stream(uf, tmp)
            staged.append((name, tmp))
        except Exception as e:
            tmp.unlink(missing_ok=True)
            failed.append({"name": name, "error": str(e)[:200]})
    added, proc_failed = await asyncio.to_thread(_process_uploaded_assets, pid, staged)
    return {"assets": added, "failed": failed + proc_failed}


@app.delete("/api/projects/{pid}/assets/{aid}")
def api_delete_asset(pid: str, aid: str):
    with store.project_lock(pid):
        proj = _get(pid)
        asset = next((a for a in proj.assets if a.id == aid), None)
        if not asset:
            raise HTTPException(404, "素材不存在")
        store.cleanup_asset_files(pid, asset)
        proj.assets = [a for a in proj.assets if a.id != aid]
        for s in proj.segments:
            if s.asset_id == aid:
                s.asset_id = None
                s.asset_start = 0.0
        # 素材变了，旧成片时间线不再准确；清掉残留 timeline，避免前端展示过期数据
        if proj.settings and "timeline" in proj.settings:
            proj.settings = {k: v for k, v in proj.settings.items() if k != "timeline"}
        save_project(proj)
        return {"ok": True}


@app.post("/api/projects/{pid}/assets/reorder")
def api_reorder_assets(pid: str, body: dict = None):
    """调整素材顺序（前端拖拽/上下移后保存）。body: {ids: [...]}"""
    with store.project_lock(pid):
        proj = _get(pid)
        ids = (body or {}).get("ids") or []
        if not ids:
            raise HTTPException(400, "缺少顺序")
        by_id = {a.id: a for a in proj.assets}
        ordered = [by_id[i] for i in ids if i in by_id]
        rest = [a for a in proj.assets if a.id not in set(ids)]
        proj.assets = ordered + rest
        save_project(proj)
        return {"ok": True, "assets": [a.model_dump() for a in proj.assets]}


@app.patch("/api/projects/{pid}/assets/{aid}")
def api_update_asset(pid: str, aid: str, body: dict = None):
    """修改素材标注（房间名）。body: {room: "客厅"|""}"""
    with store.project_lock(pid):
        proj = _get(pid)
        asset = next((a for a in proj.assets if a.id == aid), None)
        if not asset:
            raise HTTPException(404, "素材不存在")
        body = body or {}
        if "room" in body:
            room = (body.get("room") or "").strip() or None
            asset.room = room
            # 同步 tags 里的房间标签
            rooms = {r for r, _ in realestate.ROOM_RULES}
            asset.tags = [t for t in (asset.tags or []) if t not in rooms]
            if room:
                asset.tags.append(room)
        save_project(proj)
        return {"ok": True, "asset": asset.model_dump()}


@app.get("/api/projects/{pid}/assets/{aid}/thumb")
def api_asset_thumb(pid: str, aid: str):
    proj = _get(pid)
    asset = next((a for a in proj.assets if a.id == aid), None)
    if not asset or not asset.thumb:
        raise HTTPException(404)
    p = abs_path(pid, asset.thumb)
    if not p or not p.exists():
        raise HTTPException(404)
    return FileResponse(p)


@app.get("/api/projects/{pid}/assets/{aid}/file")
def api_asset_file(pid: str, aid: str):
    proj = _get(pid)
    asset = next((a for a in proj.assets if a.id == aid), None)
    if not asset:
        raise HTTPException(404)
    p = abs_path(pid, asset.path)
    if not p or not p.exists():
        raise HTTPException(404)
    return FileResponse(p)


@app.post("/api/projects/{pid}/assets/{aid}/analyze")
def api_reanalyze(pid: str, aid: str):
    proj = _get(pid)
    asset = next((a for a in proj.assets if a.id == aid), None)
    if not asset:
        raise HTTPException(404)
    # 分析可能耗时，锁外做
    analysis = None
    if asset.kind == "video":
        analysis = analyzer.analyze_video(abs_path(pid, asset.path))
    with store.project_lock(pid):
        proj = _get(pid)
        asset = next((a for a in proj.assets if a.id == aid), None)
        if not asset:
            raise HTTPException(404)
        if analysis is not None:
            asset.analysis = analysis
        asset.tags = analyzer.auto_tag_asset(asset)
        save_project(proj)
        return {"asset": asset.model_dump()}


@app.post("/api/projects/{pid}/analyze-all")
def api_analyze_all(pid: str):
    proj = _get(pid)
    analyses = {}
    for asset in proj.assets:
        if asset.kind == "video":
            try:
                analyses[asset.id] = analyzer.analyze_video(abs_path(pid, asset.path))
            except Exception as e:
                logger.warning("视频分析失败(%s/%s): %s", pid, asset.id, e)
    with store.project_lock(pid):
        proj = _get(pid)
        for asset in proj.assets:
            if asset.id in analyses:
                asset.analysis = analyses[asset.id]
            asset.tags = analyzer.auto_tag_asset(asset)
        save_project(proj)
        return {"assets": [a.model_dump() for a in proj.assets]}


def _describe_assets_batch(pid: str, asset_ids: list[str] | None = None, force: bool = False) -> tuple[int, list]:
    """批量调用视觉 API 识别素材画面内容（并发网络调用放锁外，写回放锁内）。"""
    proj = _get(pid)
    targets = [
        a for a in proj.assets
        if a.kind in ("image", "video")
        and (asset_ids is None or a.id in asset_ids)
        and (force or not (a.caption or "").strip())
    ]
    if not targets:
        return 0, proj.assets

    def _describe_one(a):
        p = abs_path(pid, a.path)
        if not p or not p.exists():
            return a.id, None
        try:
            return a.id, vision.describe_asset(p, a.kind, a.duration)
        except Exception as e:
            logger.warning("视觉识别素材失败(%s/%s): %s", pid, a.id, e)
            return a.id, None

    results: dict[str, dict] = {}
    workers = max(1, min(4, len(targets)))
    if workers == 1:
        aid, vres = _describe_one(targets[0])
        if vres:
            results[aid] = vres
    else:
        with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
            for aid, vres in pool.map(_describe_one, targets):
                if vres:
                    results[aid] = vres

    with store.project_lock(pid):
        fresh = _get(pid)
        for a in fresh.assets:
            vres = results.get(a.id)
            if vres:
                a.caption = vres.get("caption", "")
                a.vision_meta = vres
                if vres.get("tags"):
                    a.tags = list(dict.fromkeys((a.tags or []) + vres["tags"]))
        save_project(fresh)
        return len(results), fresh.assets


@app.post("/api/projects/{pid}/assets/describe-all")
def api_describe_all_assets(pid: str, body: dict = None):
    """使用视觉 API 识别项目中所有图片/视频的画面内容。"""
    if not providers.is_vision_ready():
        raise HTTPException(400, "未配置视觉理解模型：请到右上角 ⚙ 设置中配置支持视觉的模型（如通义 Qwen-VL / 豆包视觉 / GPT-4o）")
    force = bool((body or {}).get("force", False))
    count, assets = _describe_assets_batch(pid, force=force)
    return {"described": count, "assets": [a.model_dump() for a in assets]}


@app.post("/api/projects/{pid}/assets/{aid}/describe")
def api_describe_single_asset(pid: str, aid: str):
    """重新识别单个素材的画面内容。"""
    if not providers.is_vision_ready():
        raise HTTPException(400, "未配置视觉理解模型")
    count, assets = _describe_assets_batch(pid, asset_ids=[aid], force=True)
    asset = next((a for a in assets if a.id == aid), None)
    if not asset:
        raise HTTPException(404, "素材不存在")
    return {"described": count, "asset": asset.model_dump()}


# ----------------------------- 文案 -----------------------------

@app.post("/api/projects/{pid}/script/generate")
def api_generate_script(pid: str, req: GenerateScriptRequest):
    _get(pid)
    preset = presets.get_preset(req.scene)
    text, source = script_gen.generate_script(
        req.topic, req.audience, req.tone, req.duration,
        req.extra, req.source, scene=req.scene,
    )
    max_chars = preset.max_chars if preset else 0
    with store.project_lock(pid):
        proj = _get(pid)
        if proj.output and not proj.output_srt and proj.segments:
            proj.output_srt = _build_srt_text(proj.segments, (proj.settings or {}).get("timeline"))
        proj.topic = req.topic
        proj.script = text
        proj.ai_script_source = source
        if preset:
            proj.settings = {**(proj.settings or {}), "scene": preset.id}
        proj.segments = []
        save_project(proj)
    return {"script": text, "source": source,
            "sentences": script_gen.split_sentences(text, max_chars=max_chars),
            "estimate_duration": script_gen.estimate_duration(text),
            "scene": preset.id if preset else ""}


@app.post("/api/projects/{pid}/script/estimate")
def api_estimate(pid: str, body: dict):
    text = body.get("text", "")
    return {"duration": script_gen.estimate_duration(text),
            "sentences": script_gen.split_sentences(text)}


# ----------------------------- 配音 -----------------------------

def _synthesize_segments(pid: str, texts: list[str], voice: str, rate: str,
                         old_segments: list[ScriptSegment], force: bool = False,
                         on_progress=None) -> list[ScriptSegment]:
    """为若干句文案并发生成分镜配音：同文同音色且文件存在时复用旧配音，否则并发合成。

    返回的每个分镜 audio_voice/audio_rate 记录生成参数，换音色/语速时会自动重做。
    on_progress(i, total, text) 可选，用于上报逐句进度。
    """
    adir = audio_dir(pid)
    adir.mkdir(parents=True, exist_ok=True)
    old_by_text: dict[str, ScriptSegment] = {}
    for s in old_segments:
        old_by_text.setdefault(s.text, s)

    def _content_path(src: Path) -> Path:
        """按内容哈希命名配音文件，同文同音色天然去重，也避免按序号命名被后续镜头覆盖。"""
        h = hashlib.sha1(src.read_bytes()).hexdigest()[:12]
        return adir / f"{h}.wav"

    total = max(1, len(texts))
    out: list[ScriptSegment | None] = [None] * len(texts)
    todo: list[tuple[int, str, str]] = []
    done_cnt = 0

    for i, text in enumerate(texts):
        sid = f"seg{i:02d}"
        prev = old_by_text.get(text)
        reuse = False
        if prev and not force and tts.audio_is_reusable(prev.model_dump(), voice, rate):
            ap = abs_path(pid, prev.audio_path)
            reuse = bool(ap and ap.exists())
        if reuse:
            seg = prev.model_copy(deep=True)
            seg.id = sid
            src = abs_path(pid, prev.audio_path)
            try:
                dst = _content_path(src)
                if not dst.exists():
                    dst.write_bytes(src.read_bytes())
                seg.audio_path = str(dst.relative_to(project_dir(pid)))
            except Exception as e:
                logger.warning("复用配音去重失败(%s): %s", sid, e)
            out[i] = seg
            done_cnt += 1
            if on_progress:
                on_progress(done_cnt - 1, total, text)
        else:
            todo.append((i, sid, text))

    cancel_ev = cancel.get_event()

    def _synth_one(item: tuple[int, str, str]) -> tuple[int, str, ScriptSegment]:
        idx, sid, text = item
        with cancel.scoped_event(cancel_ev):
            cancel.check()
            r = tts.synthesize_segment(text, voice, rate, adir, f"{sid}_{new_id()}")
            wav = Path(r["audio_path"])
            try:
                dst = _content_path(wav)
                if dst != wav:
                    wav.replace(dst)
                    wav = dst
            except Exception as e:
                logger.warning("配音内容哈希重命名失败(%s): %s", sid, e)
            seg = ScriptSegment(
                id=sid, text=text,
                audio_path=str(wav.relative_to(project_dir(pid))),
                audio_duration=r["duration"], subtitle_chunks=r["chunks"],
                audio_voice=voice, audio_rate=rate,
            )
            return idx, text, seg

    if todo:
        workers = max(1, min(3, len(todo)))
        if workers == 1:
            idx, text, seg = _synth_one(todo[0])
            out[idx] = seg
            done_cnt += 1
            if on_progress:
                on_progress(done_cnt - 1, total, text)
        else:
            with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
                futs = {pool.submit(_synth_one, item): item for item in todo}
                try:
                    for fut in concurrent.futures.as_completed(futs):
                        cancel.check()
                        idx, text, seg = fut.result()
                        out[idx] = seg
                        done_cnt += 1
                        if on_progress:
                            on_progress(done_cnt - 1, total, text)
                except Exception:
                    for f in futs:
                        f.cancel()
                    raise

    result = [s for s in out if s is not None]
    _cleanup_orphan_audio(pid, result)
    return result


def _cleanup_orphan_audio(pid: str, segs: list[ScriptSegment], force: bool = False) -> None:
    """删除 audio/ 下不再被任何分镜引用的配音文件（换音色/改文案后留下的旧文件）。

    任务进行中时跳过（除非 force）：后台 TTS 刚生成的新 wav 还没写进 segments，
    此时按旧 segments 清理会误删。
    """
    if not force and _active_job_for(pid):
        return
    try:
        adir = audio_dir(pid)
        keep = {Path(s.audio_path).name for s in segs if s.audio_path}
        for f in adir.glob("*.wav"):
            if f.name not in keep:
                f.unlink(missing_ok=True)
        for f in adir.glob("*.mp3"):
            if f.name not in keep:
                f.unlink(missing_ok=True)
    except Exception as e:
        logger.warning("清理孤儿配音文件失败(%s): %s", pid, e)


@app.post("/api/projects/{pid}/tts")
def api_tts(pid: str, body: dict = None):
    """按当前文案拆句并合成配音，返回分镜列表（带字幕时间轴）。"""
    body = body or {}
    proj = _get(pid)
    script_text = body["script"] if body.get("script") is not None else proj.script
    if not str(script_text).strip():
        raise HTTPException(400, "文案为空")
    voice = body.get("voice") or proj.voice
    rate = body.get("rate") or proj.voice_rate
    force = bool(body.get("force", False))
    sentences = script_gen.split_sentences(script_text)
    # TTS 耗时放锁外执行，避免长时间阻塞同项目的读写接口
    segs = _synthesize_segments(pid, sentences, voice, rate, proj.segments, force)
    with store.project_lock(pid):
        fresh = _get(pid)
        fresh.script = script_text
        fresh.voice, fresh.voice_rate = voice, rate
        fresh.segments = segs
        save_project(fresh)
        return {"segments": [s.model_dump() for s in fresh.segments]}


@app.get("/api/projects/{pid}/segments/{sid}/audio")
def api_seg_audio(pid: str, sid: str):
    proj = _get(pid)
    seg = next((s for s in proj.segments if s.id == sid), None)
    if not seg or not seg.audio_path:
        raise HTTPException(404)
    p = abs_path(pid, seg.audio_path)
    if not p or not p.exists():
        raise HTTPException(404)
    return FileResponse(p)


@app.post("/api/projects/{pid}/bgm")
async def api_upload_bgm(pid: str, file: UploadFile = File(...)):
    """上传背景音乐并写入主题配置。"""
    _get(pid)
    name = file.filename or "bgm.mp3"
    kind = store.guess_kind(name)
    if kind != "audio":
        raise HTTPException(400, "请上传音频文件（mp3/wav/m4a）")
    d = project_dir(pid) / "bgm"
    d.mkdir(exist_ok=True)
    ext = Path(name).suffix.lower() or ".mp3"
    dst = d / f"{new_id('bgm')}{ext}"
    await _save_upload_stream(file, dst, max_bytes=50 * 1024 * 1024)
    with store.project_lock(pid):
        proj = _get(pid)
        theme = get_theme(proj.theme_id, proj.theme)
        theme.bgm = str(dst.relative_to(project_dir(pid)))
        proj.theme = {**(proj.theme or {}), "bgm": theme.bgm}
        save_project(proj)
    # 清理早期上传的旧 BGM 文件（保留最近 5 个）
    try:
        files = sorted(d.glob("*"), key=lambda f: f.stat().st_mtime, reverse=True)
        for f in files[5:]:
            if f != dst:
                f.unlink(missing_ok=True)
    except Exception:
        pass
    return {"bgm": theme.bgm, "name": name,
            "url": f"/api/projects/{pid}/bgm/{dst.name}"}


@app.get("/api/projects/{pid}/bgm-file")
def api_get_bgm_file(pid: str):
    """获取当前项目主题的背景音乐。"""
    proj = _get(pid)
    theme = get_theme(proj.theme_id, proj.theme)
    if not theme.bgm:
        raise HTTPException(404)
    if theme.bgm in ("random", "auto") or str(theme.bgm).startswith("output"):
        p = bgm.resolve_track(theme.bgm)
    else:
        p = abs_path(pid, theme.bgm)
    if not p or not p.exists():
        raise HTTPException(404)
    return FileResponse(p)


@app.get("/api/projects/{pid}/bgm/{name}")
def api_get_bgm(pid: str, name: str):
    _get(pid)
    p = project_dir(pid) / "bgm" / Path(name).name
    if not p.exists():
        raise HTTPException(404)
    return FileResponse(p)


@app.post("/api/projects/{pid}/preview/voice")
def api_preview_voice(pid: str, body: dict):
    """试听一句（不落盘到项目分镜）。"""
    _get(pid)
    text = (body.get("text") or "").strip()
    voice = body.get("voice") or "zh-CN-XiaoxiaoNeural"
    rate = body.get("rate") or "+0%"
    if not text:
        raise HTTPException(400, "text 为空")
    d = project_dir(pid) / "preview"
    d.mkdir(exist_ok=True)
    name = f"pv_{new_id()}.wav"
    try:
        r = tts.synthesize_segment(text[:120], voice, rate, d, name[:-4])
        # 只保留最近 10 个试听文件
        try:
            files = sorted(d.glob("*"), key=lambda f: f.stat().st_mtime, reverse=True)
            for f in files[10:]:
                f.unlink(missing_ok=True)
        except Exception:
            pass
        return {"audio_url": f"/api/projects/{pid}/preview/{name}", "duration": r["duration"]}
    except Exception as e:
        raise HTTPException(500, str(e))


@app.get("/api/projects/{pid}/preview/{name}")
def api_preview_file(pid: str, name: str):
    _get(pid)
    p = project_dir(pid) / "preview" / Path(name).name
    if not p.exists():
        raise HTTPException(404)
    return FileResponse(p)


# ----------------------------- 分镜 -----------------------------

@app.post("/api/projects/{pid}/match")
def api_match(pid: str, body: dict = None):
    """为分镜自动匹配素材（保留已指定且有效的 asset_id）。"""
    with store.project_lock(pid):
        proj = _get(pid)
        if not proj.segments:
            raise HTTPException(400, "还没有配音分镜，请先生成配音")
        valid = {a.id for a in proj.assets}
        segs = [s.model_dump() for s in proj.segments]
        for s in segs:
            if s.get("asset_id") not in valid:
                s["asset_id"] = None
        from .matcher import match_segments
        todo = [s for s in segs if not s.get("asset_id")]
        if todo:
            matched = match_segments(todo, proj.assets)
            # match_segments 内部按顺序填充 asset_id
            mi = 0
            for s in segs:
                if not s.get("asset_id"):
                    m = matched[mi]
                    mi += 1
                    s["asset_id"] = m.get("asset_id")
                    s["asset_start"] = m.get("asset_start", 0.0)
                    s["match_reason"] = m.get("match_reason", "")
                    s["keywords"] = m.get("keywords", [])
        proj.segments = [ScriptSegment(**s) for s in segs]
        save_project(proj)
        return {"segments": [s.model_dump() for s in proj.segments]}


@app.post("/api/projects/{pid}/segments")
def api_update_segments(pid: str, body: dict):
    with store.project_lock(pid):
        proj = _get(pid)
        segs = body.get("segments")
        if not isinstance(segs, list):
            raise HTTPException(400)
        old = {s.id: s for s in proj.segments}
        new_segs = []
        for s in segs:
            sid = s.get("id") or new_id("s")
            base = old[sid].model_dump() if sid in old else {}
            base.update(s)
            if base.get("audio_path") and abs_path(pid, base["audio_path"]) is None:
                base["audio_path"] = None
            base["id"] = sid
            base.setdefault("text", "")
            base.setdefault("duration", 3.0)
            new_segs.append(ScriptSegment(**base))
        proj.segments = new_segs
        save_project(proj)
        return {"segments": [s.model_dump() for s in proj.segments]}


@app.post("/api/projects/{pid}/segments/add")
def api_add_segment(pid: str, body: dict = None):
    """为粗剪模式创建空分镜（无文案），或手动添加分镜。"""
    with store.project_lock(pid):
        body = body or {}
        proj = _get(pid)
        count = int(body.get("count") or 4)
        asset_ids = body.get("asset_ids")
        assets = [a for a in proj.assets if (not asset_ids or a.id in asset_ids) and a.kind in ("video", "image")]
        new_segs = list(proj.segments)
        for i in range(count):
            a = assets[i % len(assets)] if assets else None
            dur = float(body.get("duration") or 3.5)
            start = 0.0
            if a and a.kind == "video":
                hl = (a.analysis or {}).get("highlights") or []
                h = hl[0] if hl else None
                if h:
                    start = float(h.get("start", 0.0))
                    dur = min(dur, float(h.get("end", dur)) - start) if h.get("end", 0) > start else dur
            new_segs.append(ScriptSegment(
                id=f"seg{len(new_segs):02d}", text="", asset_id=a.id if a else None,
                asset_start=start, duration=round(dur, 2), title="", effect="kenburns",
            ))
        proj.segments = new_segs
        save_project(proj)
        return {"segments": [s.model_dump() for s in proj.segments]}


# ----------------------------- 预览帧 -----------------------------

@app.get("/api/projects/{pid}/preview-frame")
def api_preview_frame(pid: str, t: float = 1.0, seg: str = "", v: int = 0,
                      asset_id: str = "", at: float | None = None):
    """合成一帧预览图（指定素材时间点/片头卡/分镜帧/占位），返回 JPEG。"""
    from fastapi.responses import Response
    import io

    proj = _get(pid)
    theme = get_theme(proj.theme_id, proj.theme)
    W, H = theme.width, theme.height
    img = None
    if asset_id:
        asset = next((a for a in proj.assets if a.id == asset_id), None)
        if asset and asset.kind in ("video", "image"):
            ap = abs_path(pid, asset.path)
            if ap and ap.exists():
                ts = max(0.0, float(at if at is not None else t))
                img = render._extract_preview_frame(ap, asset.kind, ts, 480, 360)
    elif seg == "__intro__":
        img = render.make_card(theme, theme.intro_title or proj.topic or proj.name,
                               subtitle=theme.intro_sub or "AI 文案 · 智能配音 · 自动剪辑",
                               badge=theme.intro_badge or "AUTO VIDEO", kind="intro")
    elif seg == "__outro__":
        img = render.make_card(theme, theme.outro_text or "谢谢观看", subtitle=theme.watermark or proj.name,
                               cta=theme.outro_cta or "点赞 · 收藏 · 关注", kind="outro")
    else:
        s = next((x for x in proj.segments if x.id == seg), None) if seg else (proj.segments[0] if proj.segments else None)
        if s:
            asset = next((a for a in proj.assets if a.id == s.asset_id), None)
            if asset and asset.kind in ("video", "image"):
                ap = abs_path(pid, asset.path)
                img = render._extract_preview_frame(ap, asset.kind, float(s.asset_start or 0), W, H)
            else:
                img = render.make_placeholder(theme, s.text)
        else:
            img = render.make_placeholder(theme, proj.topic or proj.script[:40] or proj.name)
    if img is None:
        img = render.make_placeholder(theme, proj.name)
    # 缩放到预览大小
    img.thumbnail((960, 960))
    buf = io.BytesIO()
    img.convert("RGB").save(buf, format="JPEG", quality=86)
    return Response(content=buf.getvalue(), media_type="image/jpeg")


# ----------------------------- 渲染任务 -----------------------------

JOBS_MAX = 60  # 内存里最多保留的任务记录数（超出时清理最早结束的）
RENDER_MAX_CONCURRENCY = max(1, int(os.environ.get("RENDER_MAX_CONCURRENCY", "2") or "2"))
RENDER_SEMAPHORE = threading.BoundedSemaphore(RENDER_MAX_CONCURRENCY)


def _prune_jobs() -> None:
    """清理已完成/失败且最旧的任务记录，避免 JOBS 表无限增长。"""
    with JOBS_LOCK:
        if len(JOBS) <= JOBS_MAX:
            return
        finished = [j for j in JOBS.values() if j.get("status") in ("done", "error", "cancelled")]
        finished.sort(key=lambda j: j.get("created_at", 0))
        for j in finished[: len(JOBS) - JOBS_MAX]:
            JOBS.pop(j["job_id"], None)


def _active_job_for(pid: str) -> dict | None:
    """同一项目已有排队/运行中的任务时返回它（防止重复提交）。"""
    with JOBS_LOCK:
        for j in list(JOBS.values()):
            if j.get("project_id") == pid and j.get("status") in ("queued", "running"):
                return j
    return None


def _get_job(job_id: str) -> dict | None:
    with JOBS_LOCK:
        return JOBS.get(job_id)


class JobCancelled(Exception):
    """任务被用户取消。"""


def _update_job(job: dict, **fields) -> None:
    """在 JOBS_LOCK 保护下原子更新任务状态字段，避免与 /api/jobs 轮询并发读写冲突。"""
    with JOBS_LOCK:
        job.update(fields)


def _progress_cb(job: dict):
    def cb(info: dict):
        cancel.check()  # 任务被取消时抛 cancel.Cancelled
        with JOBS_LOCK:
            job["progress"] = info.get("progress", job.get("progress", 0))
            job["stage"] = info.get("stage", "")
            job["detail"] = info.get("detail", "")
            job["logs"] = info.get("log", [])
    return cb


def _start_job(pid: str, target, *args, meta: dict | None = None) -> dict:
    """创建一个后台任务并在线程中执行 target(job, *args)。

    受全局 RENDER_SEMAPHORE 并发限流保护，排队期间仍响应取消请求；
    若同项目已有进行中的任务则直接复用。
    """
    with JOBS_LOCK:
        existing = None
        for j in JOBS.values():
            if j.get("project_id") == pid and j.get("status") in ("queued", "running"):
                existing = j
                break
        if existing:
            return {"job_id": existing["job_id"], "status": existing["status"], "reused": True}
        job_id = new_id("j")
        ev = threading.Event()
        job = {"job_id": job_id, "project_id": pid, "status": "queued",
               "progress": 0.0, "stage": "排队中", "detail": "", "logs": [],
               "result": None, "error": None, "created_at": time.time(),
               "_cancel_event": ev}
        if meta:
            job.update(meta)
        JOBS[job_id] = job

    def runner():
        cancel.set_event(ev)
        acquired = False
        try:
            while not acquired:
                cancel.check()
                if RENDER_SEMAPHORE.acquire(timeout=0.2):
                    acquired = True
                else:
                    _update_job(job, stage="排队中", detail="等待空闲渲染槽位…")
            cancel.check()
            _update_job(job, status="running", detail="")
            target(job, *args)
            cancel.check()
            _update_job(job, progress=1.0, stage="完成", status="done")
        except (JobCancelled, cancel.Cancelled):
            _update_job(job, status="cancelled", stage="已取消", error=None)
        except Exception as e:
            import traceback
            tb = traceback.format_exc()[-2000:]
            logger.error("后台任务执行失败(%s/%s): %s", job_id, pid, e)
            _update_job(job, status="error", error=str(e), traceback=tb, stage="失败")
        finally:
            if acquired:
                RENDER_SEMAPHORE.release()
            cancel.set_event(None)
            with JOBS_LOCK:
                job.pop("_cancel_event", None)
            _prune_jobs()

    threading.Thread(target=runner, daemon=True).start()
    return {"job_id": job_id, "status": "queued"}


def _run_render_job(job: dict, pid: str, req: RenderRequest):
    proj = load_project(pid)
    job["stage"] = "开始"
    res = render.render_project(proj, render.Progress(_progress_cb(job)), quality=req.quality,
                                mode=req.mode, force_tts=req.force_tts)
    job["result"] = res


@app.post("/api/projects/{pid}/render")
def api_render(pid: str, req: RenderRequest):
    _get(pid)
    return _start_job(pid, _run_render_job, pid, req)


@app.get("/api/jobs/{job_id}")
def api_job(job_id: str):
    with JOBS_LOCK:
        job = JOBS.get(job_id)
        if not job:
            raise HTTPException(404, "任务不存在")
        return {k: v for k, v in job.items() if not k.startswith("_")}


# ----------------------------- 房产一键生成 -----------------------------

def _build_property_seg_defs(info: dict, assets: list, use_llm: bool = True) -> tuple[list[dict], str]:
    """按房源信息 + 素材生成逐镜口播草稿（本地模板或 LLM 改写）。"""
    try:
        seg_defs = realestate.build_property_script(info, assets)
    except ValueError as e:
        raise HTTPException(400, str(e))
    if not seg_defs:
        raise HTTPException(400, "没有可用的房源照片或视频")
    source = "local"
    if use_llm and providers.is_llm_ready():
        rewritten = script_gen.llm_rewrite_property(info, [sd["text"] for sd in seg_defs])
        if rewritten and len(rewritten) == len(seg_defs):
            for sd, line in zip(seg_defs, rewritten):
                sd["text"] = line
            source = "llm"
    return seg_defs, source


@app.post("/api/projects/{pid}/property-info")
def api_property_info(pid: str, body: dict = None):
    """保存房源信息（用于前端回显与再次生成）。"""
    with store.project_lock(pid):
        proj = _get(pid)
        body = body or {}
        info = body.get("property") if isinstance(body.get("property"), dict) else body
        proj.settings = {**(proj.settings or {}), "property": info}
        save_project(proj)
        return {"ok": True, "property": proj.settings["property"]}


@app.post("/api/projects/{pid}/script-preview")
def api_script_preview(pid: str, body: dict = None):
    """只生成口播文案草稿（不配音、不渲染），供用户先看/改，确认后再生成视频。"""
    body = body or {}
    proj = _get(pid)
    assets = [a for a in proj.assets if a.kind in ("video", "image")]
    if not assets:
        raise HTTPException(400, "请先上传房源照片或视频")
    info = body.get("property") or {}
    seg_defs, script_source = _build_property_seg_defs(info, assets, body.get("use_llm", True))
    by_id = {a.id: a for a in proj.assets}
    out = []
    for sd in seg_defs:
        a = by_id.get(sd["asset_id"])
        out.append({"asset_id": sd["asset_id"], "text": sd["text"], "title": sd.get("title", ""),
                    "asset_name": a.name if a else "", "room": getattr(a, "room", None) or "",
                    "thumb_url": f"/api/projects/{pid}/assets/{sd['asset_id']}/thumb" if a and a.thumb else None})
    with store.project_lock(pid):
        fresh = _get(pid)
        fresh.settings = {**(fresh.settings or {}), "property": info}
        save_project(fresh)
    return {"lines": out, "script_source": script_source}


@app.post("/api/projects/{pid}/storyboard-preview")
def api_storyboard_preview(pid: str, body: dict = None):
    """通用分镜预览：支持视觉 API 识别画面 + AI 导演智能编排，以及本地顺序/语义回退。"""
    from collections import defaultdict
    from .matcher import match_segments, pick_segment_start

    body = body or {}
    proj = _get(pid)
    visual = [a for a in proj.assets if a.kind in ("video", "image")]
    if not visual:
        raise HTTPException(400, "请先上传图片或视频素材")

    mode = (body.get("mode") or "auto").strip()
    scene = (body.get("scene") or (proj.settings or {}).get("scene") or "").strip()
    preset = presets.get_preset(scene)
    script_text = (body.get("script") or "").strip()
    topic = (body.get("topic") or "").strip()
    audience = (body.get("audience") or "").strip()
    tone = (body.get("tone") or (preset.tone if preset else "专业、自然、有感染力")).strip()
    duration = max(10, min(300, int(body.get("duration") or (preset.duration if preset else 30))))
    extra = (body.get("extra") or "").strip()
    match_mode = (body.get("match_mode") or "ai_director").strip()
    default_trans = preset.transition if preset else "natural"
    effect_cycle = list(preset.effect_cycle) if preset else ["zoom_in", "kenburns", "zoom_out"]

    if mode == "auto":
        mode = "text" if script_text else "ai"
    if mode == "text" and not script_text:
        mode = "ai"
    if mode == "ai" and not topic and not script_text:
        # 零输入全自动模式：根据素材画面描述/文件名或项目名自动推导主题
        hints = [((a.caption or "").strip() or (a.name or "").strip())[:18] for a in visual[:3]]
        hints = [h for h in hints if h]
        topic = "、".join(hints) if hints else (proj.topic or proj.name or "精彩实拍视频")

    # 1) AI 导演模式：若配置了视觉模型，先补齐尚未识别的画面描述，再由大模型基于画面内容做导演编排
    directed_by_ai = False
    if match_mode == "ai_director" and providers.is_llm_ready():
        if providers.is_vision_ready() and any(not (a.caption or "").strip() for a in visual):
            try:
                _, updated_assets = _describe_assets_batch(pid, force=False)
                visual = [a for a in updated_assets if a.kind in ("video", "image")]
            except Exception as e:
                logger.warning("分镜预识别素材失败(%s): %s", pid, e)
        directed = vision.direct_storyboard(
            visual,
            mode=mode,
            script=script_text,
            topic=topic or script_text[:60],
            tone=tone,
            duration=duration,
            extra=extra,
            scene=scene,
        )
        if directed and directed.get("shots"):
            by_id = {a.id: a for a in visual}
            out = []
            for sh in directed["shots"]:
                a = by_id.get(sh["asset_id"]) or visual[0]
                out.append({
                    "asset_id": a.id,
                    "asset_start": float(sh.get("asset_start") or 0.0),
                    "text": sh["text"],
                    "title": sh.get("title", ""),
                    "effect": sh.get("effect", effect_cycle[0]),
                    "transition": sh.get("transition", default_trans),
                    "reason": sh.get("reason", ""),
                    "asset_name": a.name,
                    "caption": a.caption or "",
                    "kind": a.kind,
                    "thumb_url": f"/api/projects/{pid}/assets/{a.id}/thumb" if a.thumb else None,
                })
            script_text = directed["script"]
            script_source = directed["script_source"]
            directed_by_ai = True
            with store.project_lock(pid):
                fresh = _get(pid)
                if topic:
                    fresh.topic = topic
                fresh.script = script_text
                fresh.ai_script_source = script_source
                if preset:
                    fresh.settings = {**(fresh.settings or {}), "scene": preset.id}
                save_project(fresh)
            return {
                "lines": out,
                "script": script_text,
                "script_source": script_source,
                "directed_by_ai": directed_by_ai,
                "scene": preset.id if preset else "",
            }

    # 2) 本地 / 传统模式回退
    if mode == "ai":
        gen_topic = topic or script_text[:60]
        gen_extra = extra or (f"参考介绍：{script_text}" if (topic and script_text) else "")
        script_text, script_source = script_gen.generate_script(
            gen_topic, audience, tone, duration, gen_extra, source="auto", scene=scene
        )
    else:
        script_source = (body.get("script_source") or "user").strip()

    split_max = preset.max_chars if preset else (22 if len(visual) >= 3 else 0)
    sentences = script_gen.split_sentences(script_text, max_chars=split_max)
    if not sentences:
        raise HTTPException(400, "文案拆句后为空，请检查文字内容")

    by_id = {a.id: a for a in visual}
    out: list[dict] = []

    if match_mode == "semantic" and len(visual) > 1:
        raw_segs = [{"id": f"seg{i:02d}", "text": s, "duration": script_gen.estimate_duration(s)}
                    for i, s in enumerate(sentences)]
        matched = match_segments(raw_segs, visual)
        for i, m in enumerate(matched):
            a = by_id.get(m.get("asset_id")) or visual[0]
            out.append({
                "asset_id": a.id,
                "asset_start": float(m.get("asset_start") or 0.0),
                "text": m["text"],
                "title": "",
                "effect": effect_cycle[i % len(effect_cycle)],
                "transition": default_trans,
                "reason": m.get("match_reason", ""),
                "asset_name": a.name,
                "caption": a.caption or "",
                "kind": a.kind,
                "thumb_url": f"/api/projects/{pid}/assets/{a.id}/thumb" if a.thumb else None,
            })
    else:
        # 按用户上传/拖拽的顺序均匀分配句子到各个素材，视频自动选不重叠入点
        used_ranges: dict[str, list[tuple[float, float]]] = defaultdict(list)
        n_sent = len(sentences)
        n_vis = len(visual)
        for i, s in enumerate(sentences):
            vis_idx = min(n_vis - 1, int(i * n_vis / n_sent))
            a = visual[vis_idx]
            need = script_gen.estimate_duration(s)
            start = 0.0
            if a.kind == "video" and a.duration > 0:
                start, _ = pick_segment_start(a, need, used_ranges[a.id])
                used_ranges[a.id].append((start, start + need))
            out.append({
                "asset_id": a.id,
                "asset_start": start,
                "text": s,
                "title": "",
                "effect": (a.vision_meta or {}).get("suggested_effect") or effect_cycle[i % len(effect_cycle)],
                "transition": default_trans,
                "reason": f"按「{preset.name}」节奏编排" if preset else "按素材顺序分配",
                "asset_name": a.name,
                "caption": a.caption or "",
                "kind": a.kind,
                "thumb_url": f"/api/projects/{pid}/assets/{a.id}/thumb" if a.thumb else None,
            })

    with store.project_lock(pid):
        fresh = _get(pid)
        if topic:
            fresh.topic = topic
        fresh.script = script_text
        fresh.ai_script_source = script_source
        if preset:
            fresh.settings = {**(fresh.settings or {}), "scene": preset.id}
        save_project(fresh)

    return {
        "lines": out,
        "script": script_text,
        "script_source": script_source,
        "directed_by_ai": directed_by_ai,
        "scene": preset.id if preset else "",
    }


def _auto_build_prepare(pid: str, body: dict) -> tuple[dict, list[dict], str, int]:
    """auto-build 的同步准备阶段：支持通用视频（上传文字/AI文案）与房产模板，网络耗时放锁外。"""
    proj = _get(pid)
    assets = [a for a in proj.assets if a.kind in ("video", "image")]
    if not assets:
        raise HTTPException(400, "请先上传图片或视频素材")
    info = body.get("property") or {}
    is_property = bool((info.get("community") or "").strip())
    orientation = body.get("orientation") or "horizontal"
    scene = (body.get("scene") or (proj.settings or {}).get("scene") or "").strip()
    preset = presets.get_preset(scene)

    script_lines = body.get("script_lines")
    script_source = (body.get("script_source") or ("user" if script_lines else "local")).strip()
    if script_lines:
        by_asset = {a.id: a for a in assets}
        seg_defs = []
        for ln in script_lines:
            txt = str(ln.get("text") or "").strip()
            aid = ln.get("asset_id")
            if not txt or aid not in by_asset:
                continue
            raw_dur = ln.get("target_duration")
            if raw_dur in (None, "", 0, 0.0):
                raw_dur = ln.get("duration")
            try:
                valid_dur = render.validate_target_duration(raw_dur)
            except ValueError as e:
                raise HTTPException(400, str(e))
            seg_defs.append({
                "asset_id": aid,
                "asset_start": float(ln.get("asset_start") or 0.0),
                "duration": valid_dur,
                "target_duration": valid_dur,
                "text": txt,
                "title": str(ln.get("title") or "").strip(),
                "effect": str(ln.get("effect") or "").strip(),
                "transition": str(ln.get("transition") or "").strip(),
            })
        if not seg_defs:
            raise HTTPException(400, "文案为空：请至少保留一句口播")
        # 房产模式下：若用户删掉了结尾那句，把缺失的结尾信息（总价/电话）补到最后一句
        if is_property:
            price = (info.get("price") or "").strip()
            phone = (info.get("phone") or "").strip()
            last = seg_defs[-1]["text"]
            missing_bits = []
            if price and price not in last:
                missing_bits.append(f"总价{price}万" if not re.search(r"[万wW元]", price) else f"总价{price}")
            if phone and phone not in last:
                missing_bits.append(f"看房请联系{phone}")
            if missing_bits:
                seg_defs[-1]["text"] = last.rstrip("。！!") + "。" + "，".join(missing_bits) + "，欢迎预约。"
    elif is_property:
        seg_defs, script_source = _build_property_seg_defs(info, assets, body.get("use_llm", True))
    else:
        # 通用模式：直接传 script 或 topic 也可一键出片
        raw_script = (body.get("script") or proj.script or "").strip()
        if not raw_script:
            topic = (body.get("title") or body.get("topic") or proj.topic or proj.name or "视频介绍").strip()
            raw_script, script_source = script_gen.generate_script(
                topic,
                tone=(preset.tone if preset else "专业、自然、有感染力"),
                duration=(preset.duration if preset else 30),
                source="auto",
                scene=scene,
            )
        split_max = preset.max_chars if preset else (22 if len(assets) >= 3 else 0)
        sentences = script_gen.split_sentences(raw_script, max_chars=split_max)
        if not sentences:
            raise HTTPException(400, "请先输入文字介绍或生成文案")
        n_sent, n_vis = len(sentences), len(assets)
        effect_cycle = list(preset.effect_cycle) if preset else ["zoom_in", "kenburns", "zoom_out"]
        default_trans = preset.transition if preset else "natural"
        seg_defs = [{
            "asset_id": assets[min(n_vis - 1, int(i * n_vis / n_sent))].id,
            "asset_start": 0.0,
            "duration": 0.0,
            "text": s,
            "title": "",
            "effect": effect_cycle[i % len(effect_cycle)],
            "transition": default_trans,
        } for i, s in enumerate(sentences)]

    # 在线素材 b-roll（仅房产模式或显式开启时）
    broll_assets: list = []
    stock_cfg = load_settings().get("stock", {})
    if body.get("auto_broll", stock_cfg.get("auto_broll")) and (stock_cfg.get("pexels_key") or stock_cfg.get("pixabay_key")):
        try:
            broll_assets = stock.auto_add_broll(pid, [], info, int(stock_cfg.get("auto_broll_count") or 3))
            if broll_assets:
                broll_defs = [{"asset_id": a.id, "asset_start": 0.0, "duration": 0.0,
                               "text": "周边环境和细节画面也很加分。", "title": ""} for a in broll_assets]
                seg_defs = [seg_defs[0]] + broll_defs + seg_defs[1:]
        except Exception as e:
            logger.warning("自动补充 b-roll 素材失败(%s): %s", pid, e)
            broll_assets = []
    broll_added = len(broll_assets)

    # 仅计算构建计划（不提前覆写磁盘上的旧分镜/时间轴/主题，防止渲染失败破坏旧成片一致性 P1-01）
    if broll_assets:
        with store.project_lock(pid):
            p_broll = _get(pid)
            p_broll.assets.extend(broll_assets)
            save_project(p_broll)

    proj = _get(pid)
    default_theme = (
        ("estate_vertical" if orientation == "vertical" else "estate_warm")
        if is_property else
        (preset.theme_id if preset else ("vertical_vlog" if orientation == "vertical" else "tech_dark"))
    )
    theme_id = body.get("theme_id") or default_theme
    explicit_global_trans = (body.get("transition") or "").strip()
    transition = explicit_global_trans or (preset.transition if preset else "natural")

    if is_property:
        sub_parts = [p for p in (info.get("layout") or "", realestate._norm_area(info.get("area") or "")) if p]
        price_txt = realestate._norm_price(info.get("price") or "")
        outro_parts = [info.get("community") or "房源实景"]
        if price_txt:
            outro_parts.append(f"总价 {price_txt}")
        outro_parts.append("欢迎预约看房")
        intro_title = body.get("title") or info.get("community") or proj.name or "房源实景"
        intro_sub = " · ".join(sub_parts)
        intro_badge = "房源实景" if orientation != "vertical" else "实景看房"
        outro_text = " · ".join(outro_parts)
        outro_cta = f"看房电话 {info['phone']}" if info.get("phone") else "私信预约看房"
        watermark = info.get("agent") or ""
    else:
        intro_title = (body.get("title") or proj.topic or proj.name or "精彩呈现").strip()
        intro_sub = (body.get("subtitle") or "").strip()
        intro_badge = (body.get("badge") or "AI VIDEO").strip()
        outro_text = (body.get("outro_text") or "感谢观看").strip()
        outro_cta = (body.get("outro_cta") or "点赞 · 收藏 · 关注").strip()
        watermark = (body.get("watermark") or "").strip()

    theme_over: dict = {
        "show_avatar": bool(body.get("avatar", False)),
        "show_progress": bool(body.get("show_progress", False)),
        "intro": bool(body.get("intro", False)),
        "outro": bool(body.get("outro", False)),
        "intro_title": intro_title,
        "intro_sub": intro_sub,
        "intro_badge": intro_badge,
        "outro_text": outro_text,
        "outro_cta": outro_cta,
        "watermark": watermark,
        "transition": transition,
    }
    if body.get("bgm_volume") is not None:
        theme_over["bgm_volume"] = max(0.0, min(1.0, float(body["bgm_volume"])))
    elif preset:
        theme_over["bgm_volume"] = preset.bgm_volume
    if "bgm" in body:
        b = body.get("bgm")
        if b in ("", "none", None):
            theme_over["bgm"] = "none"
        elif b == "auto":
            theme_over["bgm"] = "auto"
        elif b == "random":
            theme_over["bgm"] = "random"
        elif (
            str(b).startswith("output")
            or (bgm.BGM_DIR / Path(str(b)).name).exists()
            or abs_path(pid, str(b)) is not None
        ):
            theme_over["bgm"] = b
        else:
            theme_over["bgm"] = "none"
    if "avatar_fullscreen" in body:
        theme_over["avatar_fullscreen"] = bool(body.get("avatar_fullscreen", False))

    av_next = {
        **(proj.avatar or {}),
        "enabled": bool(body.get("avatar", False)),
        "style": body.get("avatar_style") or (proj.avatar or {}).get("style") or "professional",
        "fullscreen": bool(body.get("avatar_fullscreen", (proj.avatar or {}).get("fullscreen", False))),
    }
    if "avatar_id" in body:
        av_next["avatar_id"] = (body.get("avatar_id") or "").strip()

    plan = {
        "theme_id": theme_id,
        "theme_over": theme_over,
        "avatar": av_next,
        "info": info,
        "scene": preset.id if preset else scene,
        "explicit_global_trans": explicit_global_trans,
        "transition": transition,
    }
    return info, seg_defs, script_source, broll_added, plan


def _run_auto_build_job(job: dict, pid: str, body: dict, seg_defs: list[dict],
                        script_source: str, plan: dict | None = None):
    """后台执行：逐句 TTS → 内存候选渲染 → 全部成功后原子提交项目（防止失败破坏旧成片/字幕 P1-01）。"""
    plan = plan or {}
    cb = _progress_cb(job)
    proj0 = _get(pid)
    voice = body.get("voice") or proj0.voice or "zh-CN-XiaoxiaoNeural"
    rate = body.get("voice_rate") or body.get("rate") or proj0.voice_rate or "+0%"
    # 逐句 TTS 放锁外执行（带进度）；同文同音色复用旧配音，换音色/语速自动重做
    def on_progress(i: int, total: int, text: str):
        cb({"progress": 0.02 + 0.18 * i / total, "stage": "配音",
            "detail": f"合成第 {i + 1}/{total} 句: {text[:18]}"})

    segs = _synthesize_segments(pid, [sd["text"] for sd in seg_defs], voice, rate,
                                proj0.segments, on_progress=on_progress)
    explicit_global_trans = plan.get("explicit_global_trans") or (body.get("transition") or "").strip()
    fallback_trans = plan.get("transition") or explicit_global_trans or "natural"
    for i, (seg, sd) in enumerate(zip(segs, seg_defs)):
        seg.asset_id = sd["asset_id"]
        seg.asset_start = float(sd.get("asset_start") or 0.0)
        td = render.validate_target_duration(sd.get("target_duration") if sd.get("target_duration") not in (None, "", 0, 0.0) else sd.get("duration"))
        seg.duration = td
        seg.target_duration = td
        seg.title = sd.get("title", "")
        # P2-02：用户显式指定全局转场时，覆写默认占位值("natural"/"")；仅保留单镜特殊转场
        seg_tr = (sd.get("transition") or "").strip()
        if explicit_global_trans and seg_tr in ("", "natural"):
            seg.transition = explicit_global_trans
        else:
            seg.transition = seg_tr or fallback_trans
        seg.effect = sd.get("effect") or ["zoom_in", "kenburns", "zoom_out"][i % 3]

    # 构造内存候选项目进行渲染（不提前修改磁盘上的旧版本数据）
    candidate = load_project(pid).model_copy(deep=True)
    if plan.get("theme_id"):
        candidate.theme_id = plan["theme_id"]
    if plan.get("theme_over"):
        candidate.theme = {**(candidate.theme or {}), **plan["theme_over"]}
    if plan.get("avatar"):
        candidate.avatar = plan["avatar"]
    cand_settings = {k: v for k, v in (candidate.settings or {}).items() if k not in ("timeline", "variants")}
    if plan.get("info"):
        cand_settings["property"] = plan["info"]
    if plan.get("scene"):
        cand_settings["scene"] = plan["scene"]
    candidate.settings = cand_settings
    candidate.segments = segs
    candidate.script = "\n".join(s.text for s in segs)
    candidate.voice = voice
    candidate.voice_rate = rate
    candidate.ai_script_source = script_source

    # 渲染阶段：把 render_project 的进度映射到 0.20~1.0；save=False, prune=False 避免提交前副作用
    def render_cb(info: dict):
        cb({"progress": 0.20 + 0.80 * float(info.get("progress", 0)),
            "stage": info.get("stage", ""), "detail": info.get("detail", "")})

    res = render.render_project(candidate, render.Progress(render_cb),
                                quality=body.get("quality") or "standard",
                                mode=body.get("mode") or "full", force_tts=False,
                                save=False, prune=False)

    # 提交前最终取消检查：若已收到取消请求，清理本次候选文件并中止；否则锁定提交态拒绝迟到取消
    try:
        _enter_commit(job)
    except cancel.Cancelled:
        Path(res["output"]).unlink(missing_ok=True)
        if res.get("cover"):
            Path(res["cover"]).unlink(missing_ok=True)
        raise

    # 渲染全部成功后，一次性原子写回分镜、文案、独立字幕快照、主题、时间轴与成片路径
    tl_by_id = {t.get("id"): t for t in (res.get("timeline") or []) if isinstance(t, dict)}
    for s in segs:
        if s.id in tl_by_id and tl_by_id[s.id].get("duration"):
            s.duration = float(tl_by_id[s.id]["duration"])
    out_rel = str(Path(res["output"]).relative_to(project_dir(pid)))
    srt_snapshot = _build_srt_text(segs, res.get("timeline") or [])
    try:
        with store.project_lock(pid):
            proj = _get(pid)
            if plan.get("theme_id"):
                proj.theme_id = plan["theme_id"]
            if plan.get("theme_over"):
                proj.theme = {**(proj.theme or {}), **plan["theme_over"]}
            if plan.get("avatar"):
                proj.avatar = plan["avatar"]
            new_settings = {k: v for k, v in (proj.settings or {}).items() if k not in ("timeline", "variants")}
            if plan.get("info"):
                new_settings["property"] = plan["info"]
            if plan.get("scene"):
                new_settings["scene"] = plan["scene"]
            new_settings["timeline"] = res.get("timeline") or []
            proj.settings = new_settings
            proj.segments = segs
            proj.script = "\n".join(s.text for s in segs)
            proj.voice = voice
            proj.voice_rate = rate
            proj.ai_script_source = script_source
            proj.output = out_rel
            proj.output_duration = float(res.get("duration") or 0.0)
            proj.output_srt = srt_snapshot
            proj.version = (proj.version or 0) + 1
            save_project(proj)
            _cleanup_orphan_audio(pid, segs, force=True)
    except Exception:
        Path(res["output"]).unlink(missing_ok=True)
        if res.get("cover"):
            Path(res["cover"]).unlink(missing_ok=True)
        raise

    # 项目保存成功后再清理历史旧输出
    protect = {Path(res["output"])}
    if res.get("cover"):
        protect.add(Path(res["cover"]))
    render._prune_outputs(project_dir(pid) / "output", keep=6, protect=protect)
    job["result"] = res


def _enter_commit(job: dict) -> None:
    """在写入最终项目状态前检查取消，并标记 committing 以拒绝迟到取消请求。"""
    cancel.check()
    with JOBS_LOCK:
        if job.get("cancel_requested"):
            raise cancel.Cancelled("任务已取消")
        job["committing"] = True


@app.post("/api/projects/{pid}/auto-build")
def api_auto_build(pid: str, body: dict = None):
    """一键生成：同步做文案/主题准备，TTS 与渲染在后台任务中完成，渲染成功后原子提交。"""
    _get(pid)
    existing = _active_job_for(pid)
    if existing:
        return {"job_id": existing["job_id"], "status": existing["status"], "reused": True}
    body = body or {}
    info, seg_defs, script_source, broll_added, plan = _auto_build_prepare(pid, body)
    job = _start_job(pid, _run_auto_build_job, pid, body, seg_defs, script_source, plan)
    job.update({"script_source": script_source, "broll_added": broll_added})
    return job


@app.post("/api/projects/{pid}/remix")
def api_remix(pid: str, body: dict = None):
    """批量混剪：同一文案/配音，随机转场+随机特效+随机 BGM 生成多版本。"""
    body = body or {}
    proj = _get(pid)
    if not proj.script.strip() and not proj.segments:
        raise HTTPException(400, "还没有文案或分镜")
    count = max(1, min(10, int(body.get("count") or 3)))
    quality = body.get("quality") or "fast"
    mode = body.get("mode") or "preview"

    def run_remix(job: dict):
        res = render.render_variants(load_project(pid), count=count, quality=quality,
                                     mode=mode, progress=render.Progress(_progress_cb(job)),
                                     prune=False)
        try:
            _enter_commit(job)
        except cancel.Cancelled:
            for v in res.get("variants") or []:
                if v.get("output"):
                    Path(v["output"]).unlink(missing_ok=True)
            raise

        # 严格持久化：若保存失败则向上抛错使任务进入 error，并保留此前已提交的混剪版本
        try:
            with store.project_lock(pid):
                pj = load_project(pid)
                pj.settings = {**(pj.settings or {}), "variants": res.get("variants", [])}
                save_project(pj)
                main_out = pj.output
        except Exception:
            for v in res.get("variants") or []:
                if v.get("output"):
                    Path(v["output"]).unlink(missing_ok=True)
            raise

        # 仅在项目保存成功后才清理历史旧文件
        render.prune_variant_outputs(pid, res.get("variants", []), main_out)
        job["result"] = res

    job = _start_job(pid, run_remix)
    job["count"] = count
    return job


@app.get("/api/projects/{pid}/variants/{name}")
def api_variant_file(pid: str, name: str):
    """下载混剪版本（按文件名）。"""
    _get(pid)
    p = project_dir(pid) / "output" / Path(name).name
    if not p.exists():
        raise HTTPException(404)
    return FileResponse(p, media_type="video/mp4")


@app.post("/api/jobs/{job_id}/cancel")
def api_job_cancel(job_id: str):
    with JOBS_LOCK:
        job = JOBS.get(job_id)
        if not job:
            raise HTTPException(404)
        if job.get("committing") or job.get("status") in ("done", "error", "cancelled"):
            raise HTTPException(409, "任务已进入最终提交阶段或已结束，无法取消")
        job["cancel_requested"] = True
        ev = job.get("_cancel_event")
        if ev is not None:
            ev.set()
    return {"ok": True}


@app.get("/api/projects/{pid}/download")
def api_download(pid: str):
    proj = _get(pid)
    if not proj.output:
        raise HTTPException(404, "尚未生成成片")
    p = abs_path(pid, proj.output)
    if not p or not p.exists():
        raise HTTPException(404, "成片文件不存在")
    return FileResponse(p, media_type="video/mp4",
                        filename=f"{proj.name or 'video'}.mp4")


@app.get("/api/projects/{pid}/output")
def api_output(pid: str):
    proj = _get(pid)
    if not proj.output:
        raise HTTPException(404)
    p = abs_path(pid, proj.output)
    if not p or not p.exists():
        raise HTTPException(404)
    return FileResponse(p, media_type="video/mp4")


@app.get("/api/projects/{pid}/cover")
def api_cover(pid: str):
    """下载成片封面图（优先匹配当前成片对应的 cover_*.jpg）。"""
    proj = _get(pid)
    out_dir = project_dir(pid) / "output"
    cand: Path | None = None
    if proj.output:
        stem = Path(proj.output).stem
        if stem.startswith("final_"):
            p = out_dir / f"cover_{stem[6:]}.jpg"
            if p.exists():
                cand = p
    if cand is None and out_dir.exists():
        covers = sorted(out_dir.glob("cover_*.jpg"), key=lambda x: x.stat().st_mtime, reverse=True)
        if covers:
            cand = covers[0]
    if cand is None or not cand.exists():
        raise HTTPException(404, "尚未生成封面图")
    return FileResponse(cand, media_type="image/jpeg", filename=f"{proj.name or 'video'}_cover.jpg")


def _fmt_srt_time(sec: float) -> str:
    ms = max(0, int(round(float(sec) * 1000)))
    h, rem = divmod(ms, 3600_000)
    m, rem = divmod(rem, 60_000)
    s, ms = divmod(rem, 1000)
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


def _build_srt_text(segments: list[ScriptSegment], timeline: list[dict] | None = None) -> str:
    """根据分镜与时间轴生成标准 UTF-8 SRT 字幕文本。"""
    if not segments:
        return ""
    tl_by_id = {x.get("id"): x for x in (timeline or []) if isinstance(x, dict)}
    entries: list[tuple[float, float, str]] = []
    cursor = 0.0
    for seg in segments:
        text = (seg.text or "").strip()
        if not text:
            continue
        st = tl_by_id.get(seg.id)
        base_t = float(st["start"]) if st and "start" in st else cursor
        dur = float(seg.audio_duration or (st.get("duration") if st else 0) or script_gen.estimate_duration(text))
        chunks = seg.subtitle_chunks or []
        if chunks:
            for ch in chunks:
                ctext = str(ch.get("text") or "").strip()
                if not ctext:
                    continue
                c0 = base_t + float(ch.get("start") or 0.0)
                c1 = max(c0 + 0.15, base_t + float(ch.get("end") or dur))
                entries.append((c0, c1, ctext))
        else:
            entries.append((base_t, max(base_t + 0.3, base_t + dur), text))
        cursor = max(cursor, base_t + dur + 0.25)
    if not entries:
        return ""
    lines: list[str] = []
    for idx, (t0, t1, txt) in enumerate(entries, 1):
        lines.append(f"{idx}\n{_fmt_srt_time(t0)} --> {_fmt_srt_time(t1)}\n{txt}\n")
    return "\n".join(lines)


@app.get("/api/projects/{pid}/subtitles.srt")
def api_subtitles_srt(pid: str):
    """导出与已提交成片对齐的标准 UTF-8 SRT 字幕文件（优先使用成片独立快照，编辑草稿不丢失）。"""
    from fastapi.responses import Response
    from urllib.parse import quote

    proj = _get(pid)
    srt_text = (proj.output_srt or "").strip()
    if not srt_text and proj.segments:
        srt_text = _build_srt_text(proj.segments, (proj.settings or {}).get("timeline"))
    if not srt_text:
        raise HTTPException(404, "暂无字幕数据")
    fname = quote(f"{proj.name or 'video'}.srt")
    return Response(
        content=srt_text.encode("utf-8"),
        media_type="application/x-subrip; charset=utf-8",
        headers={"Content-Disposition": f"attachment; filename*=UTF-8''{fname}"},
    )


# ----------------------------- 静态页面 -----------------------------

@app.get("/health")
def health():
    return {"ok": True, "time": time.time()}


app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


@app.get("/")
def index():
    return FileResponse(str(STATIC_DIR / "index.html"))
