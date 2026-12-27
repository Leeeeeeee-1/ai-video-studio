"""参考视频一键复刻路由（切镜拆解、运镜反推、严格节奏/口播完整双模式套用）。"""
from __future__ import annotations

from pathlib import Path

from fastapi import APIRouter, File, HTTPException, UploadFile
from fastapi.responses import FileResponse

from .. import replicator, store
from ..store import load_project

router = APIRouter()


def _get_proj(pid: str):
    try:
        return load_project(pid)
    except ValueError:
        raise HTTPException(400, "无效的项目 ID")
    except FileNotFoundError:
        raise HTTPException(404, "项目不存在")


@router.post("/api/projects/{pid}/replicate/analyze")
async def api_replicate_analyze(pid: str, file: UploadFile = File(...)):
    from .. import main as _main

    _get_proj(pid)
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
        proj = _get_proj(pid)
        proj.settings = {**(proj.settings or {}), "reference": blueprint}
        _main.save_project(proj)
    return {"blueprint": blueprint}


@router.get("/api/projects/{pid}/reference/thumbs/{name}")
def api_reference_thumb(pid: str, name: str):
    if "/" in name or "\\" in name or ".." in name:
        raise HTTPException(400, "非法文件名")
    p = replicator.reference_dir(pid) / "thumbs" / name
    if not p.exists():
        raise HTTPException(404, "缩略图不存在")
    return FileResponse(str(p))


@router.post("/api/projects/{pid}/replicate/apply")
def api_replicate_apply(pid: str, body: dict = None):
    from .. import main as _main

    body = body or {}
    proj = _get_proj(pid)
    blueprint = (proj.settings or {}).get("reference")
    if not blueprint:
        raise HTTPException(400, "请先上传并分析一条参考视频")
    visual = [a for a in proj.assets if a.kind in ("video", "image")]
    if not visual:
        raise HTTPException(400, "请先在第 1 步上传你自己的图片或视频素材，用于替换参考视频画面")
    topic = (body.get("topic") or proj.topic or "").strip()
    custom_script = (body.get("script") or "").strip()
    timing_mode = (body.get("timing_mode") or "strict_rhythm").strip()
    try:
        res = replicator.build_replicated_storyboard(
            pid, blueprint, visual, topic=topic, custom_script=custom_script, timing_mode=timing_mode
        )
    except Exception as e:
        raise HTTPException(400, str(e))
    rec = res.get("recommended") or {}
    with store.project_lock(pid):
        fresh = _get_proj(pid)
        if topic:
            fresh.topic = topic
        fresh.script = res["script"]
        fresh.ai_script_source = res["script_source"]
        if rec.get("theme_id"):
            fresh.theme_id = rec["theme_id"]
        if rec.get("voice_rate"):
            fresh.voice_rate = rec["voice_rate"]
        fresh.settings = {
            **(fresh.settings or {}),
            "scene": rec.get("scene") or "",
            "timing_mode": res.get("timing_mode") or "strict_rhythm",
        }
        _main.save_project(fresh)
    return res
