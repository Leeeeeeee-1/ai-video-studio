"""真人 3D 数字人与声音克隆路由。"""
from __future__ import annotations

import asyncio
from pathlib import Path

from fastapi import APIRouter, File, Form, HTTPException, UploadFile
from fastapi.responses import FileResponse

from .. import avatar_3d, tts, voice_clone
from ..config import DATA_DIR, ffmpeg_exe
from ..ffmpeg_utils import probe_media, run as ff_run
from ..store import new_id

router = APIRouter()


async def _save_upload_limited(uf: UploadFile, dst: Path, max_bytes: int = 50 * 1024 * 1024) -> int:
    written = 0
    try:
        with open(dst, "wb") as f:
            while True:
                chunk = await uf.read(1 << 20)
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


@router.get("/api/avatars")
def api_list_avatars():
    return {"avatars": avatar_3d.list_avatars()}


@router.post("/api/avatars/create")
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


@router.get("/api/avatars/{aid}/thumb")
def api_avatar_thumb(aid: str):
    if "/" in aid or "\\" in aid or ".." in aid:
        raise HTTPException(400, "非法数字人 ID")
    p = avatar_3d.AVATARS_DIR / aid / "thumb.jpg"
    if not p.exists():
        p = avatar_3d.AVATARS_DIR / aid / "source.png"
    if not p.exists():
        raise HTTPException(404, "数字人缩略图不存在")
    return FileResponse(str(p))


@router.get("/api/avatars/{aid}/preview")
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


@router.delete("/api/avatars/{aid}")
def api_delete_avatar(aid: str):
    if "/" in aid or "\\" in aid or ".." in aid:
        raise HTTPException(400, "非法数字人 ID")
    if not avatar_3d.delete_avatar(aid):
        raise HTTPException(404, "数字人不存在")
    return {"ok": True}


@router.get("/api/voices")
def api_voices():
    return {"voices": tts.VOICES + voice_clone.as_voice_options(), "clone_providers": voice_clone.PROVIDERS}


@router.get("/api/voices/cloned")
def api_cloned_voices():
    return {"voices": voice_clone.as_voice_options(), "providers": voice_clone.PROVIDERS}


def _clone_voice_sync(raw: Path, provider: str, name: str, text: str) -> dict:
    wav = raw.with_suffix(".wav")
    try:
        r = ff_run([
            ffmpeg_exe(), "-hide_banner", "-loglevel", "error", "-y", "-i", str(raw),
            "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le", str(wav),
        ], timeout=120)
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


@router.post("/api/voices/clone")
async def api_clone_voice(
    file: UploadFile = File(...),
    name: str = Form("我的音色"),
    provider: str = Form("fish"),
    text: str = Form(""),
):
    """上传一段人声录音（或浏览器录音 webm），克隆成自定义音色（Fish Audio / ElevenLabs / MiMo）。"""
    ext = Path(file.filename or "sample.mp3").suffix.lower() or ".mp3"
    if ext not in (".mp3", ".wav", ".m4a", ".aac", ".flac", ".ogg", ".webm"):
        raise HTTPException(400, "请上传 mp3 / wav / m4a / webm 等音频文件")
    d = DATA_DIR / "voice_samples"
    d.mkdir(parents=True, exist_ok=True)
    raw = d / f"{new_id('vc')}{ext}"
    await _save_upload_limited(file, raw, max_bytes=50 * 1024 * 1024)
    return await asyncio.to_thread(_clone_voice_sync, raw, provider, name, text)


@router.delete("/api/voices/cloned/{vid:path}")
def api_delete_cloned_voice(vid: str):
    if not voice_clone.delete_voice(vid):
        raise HTTPException(404, "克隆音色不存在")
    return {"ok": True}
