"""项目存储层：JSON 持久化、素材导入、路径解析。"""
from __future__ import annotations

import json
import re
import shutil
import threading
import time
import uuid
from pathlib import Path

from .config import PROJECTS_DIR
from .models import Asset, Project

VIDEO_EXT = {".mp4", ".mov", ".mkv", ".webm", ".avi", ".m4v", ".flv", ".ts"}
IMAGE_EXT = {".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp", ".heic", ".heif"}
AUDIO_EXT = {".mp3", ".wav", ".m4a", ".aac", ".flac", ".ogg"}

_PID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


def validate_pid(pid: str) -> str:
    if not isinstance(pid, str) or not _PID_RE.fullmatch(pid):
        raise ValueError(f"无效的项目 ID: {pid!r}")
    return pid


def new_id(prefix: str = "") -> str:
    return (prefix + uuid.uuid4().hex[:10])


def project_dir(pid: str) -> Path:
    validate_pid(pid)
    d = PROJECTS_DIR / pid
    d.mkdir(parents=True, exist_ok=True)
    return d


def asset_dir(pid: str) -> Path:
    d = project_dir(pid) / "assets"
    d.mkdir(parents=True, exist_ok=True)
    return d


def audio_dir(pid: str) -> Path:
    d = project_dir(pid) / "audio"
    d.mkdir(parents=True, exist_ok=True)
    return d


def render_dir(pid: str) -> Path:
    d = project_dir(pid) / "render"
    d.mkdir(parents=True, exist_ok=True)
    return d


def thumb_dir(pid: str) -> Path:
    d = project_dir(pid) / "thumbs"
    d.mkdir(parents=True, exist_ok=True)
    return d


def abs_path(pid: str, rel: str | None) -> Path | None:
    if not rel:
        return None
    base = project_dir(pid).resolve()
    # Windows 项目中的素材、配音和成片路径可能使用反斜杠。
    p = Path(str(rel).replace("\\", "/"))
    resolved = (p if p.is_absolute() else base / p).resolve()
    if not resolved.is_relative_to(base):
        return None
    return resolved


def to_rel(pid: str, p: Path) -> str:
    try:
        return p.resolve().relative_to(project_dir(pid).resolve()).as_posix()
    except Exception:
        return str(p)


def load_project(pid: str) -> Project:
    f = project_dir(pid) / "project.json"
    if not f.exists():
        raise FileNotFoundError(f"项目不存在: {pid}")
    data = json.loads(f.read_text(encoding="utf-8"))
    return Project(**data)


_SAVE_LOCKS: dict[str, threading.RLock] = {}
_SAVE_LOCKS_GUARD = threading.Lock()


def _project_lock(pid: str) -> threading.RLock:
    with _SAVE_LOCKS_GUARD:
        lock = _SAVE_LOCKS.get(pid)
        if lock is None:
            lock = threading.RLock()
            _SAVE_LOCKS[pid] = lock
        return lock


def project_lock(pid: str) -> threading.RLock:
    """项目级可重入锁：串行化同一项目的读-改-写（sync 接口在线程池并发时防止丢更新）。"""
    return _project_lock(pid)


def save_project(proj: Project) -> Project:
    """原子写入 project.json（同项目并发写入串行化，避免临时文件互相覆盖）。"""
    proj.updated_at = time.time()
    f = project_dir(proj.id) / "project.json"
    payload = proj.model_dump_json(indent=2)
    with _project_lock(proj.id):
        tmp = f.with_name(f"project.{threading.get_ident()}.tmp")
        tmp.write_text(payload, encoding="utf-8")
        tmp.replace(f)
    return proj


def create_project(name: str = "未命名项目") -> Project:
    now = time.time()
    p = Project(id=new_id("p"), name=name, created_at=now, updated_at=now)
    save_project(p)
    return p


def list_projects() -> list[dict]:
    if not PROJECTS_DIR.exists():
        return []
    out = []
    for d in PROJECTS_DIR.iterdir():
        if not d.is_dir():
            continue
        f = d / "project.json"
        if not f.exists():
            continue
        try:
            data = json.loads(f.read_text(encoding="utf-8"))
            out.append({
                "id": data["id"],
                "name": data.get("name", ""),
                "updated_at": data.get("updated_at", 0),
                "assets": len(data.get("assets", [])),
                "segments": len(data.get("segments", [])),
                "output": data.get("output"),
            })
        except Exception:
            continue
    out.sort(key=lambda x: float(x.get("updated_at") or 0), reverse=True)
    return out


def delete_project(pid: str) -> None:
    validate_pid(pid)
    d = PROJECTS_DIR / pid
    lock = _project_lock(pid)
    with lock:
        if d.exists():
            shutil.rmtree(d)
    # 释放该项目的锁对象，避免字典长期增长
    with _SAVE_LOCKS_GUARD:
        if _SAVE_LOCKS.get(pid) is lock:
            _SAVE_LOCKS.pop(pid, None)


def guess_kind(filename: str) -> str | None:
    ext = Path(filename).suffix.lower()
    if ext in VIDEO_EXT:
        return "video"
    if ext in IMAGE_EXT:
        return "image"
    if ext in AUDIO_EXT:
        return "audio"
    return None


def _convert_heic(src: Path, dst: Path) -> bool:
    """把 HEIC 转成 JPG：优先 pillow-heif，其次 macOS sips。"""
    try:
        import pillow_heif
        pillow_heif.register_heif_opener()
        from PIL import Image
        with Image.open(src) as im:
            im.convert("RGB").save(dst, quality=92)
        return dst.exists()
    except Exception:
        pass
    try:
        import subprocess
        r = subprocess.run(["sips", "-s", "format", "jpeg", str(src), "--out", str(dst)],
                           capture_output=True, timeout=60)
        return r.returncode == 0 and dst.exists()
    except Exception:
        return False


def probe_and_import(pid: str, src: Path, name: str) -> Asset:
    """复制素材并探测元数据、生成缩略图。HEIC 自动转 JPG 以便处理。"""
    from .ffmpeg_utils import probe_media, make_thumbnail

    kind = guess_kind(name) or guess_kind(src.name) or "video"
    aid = new_id("a")
    ext = Path(name).suffix.lower() or src.suffix.lower() or ".mp4"
    dst = asset_dir(pid) / f"{aid}{ext}"
    try:
        shutil.copyfile(src, dst)

        # HEIC/HEIF（iPhone 照片）：尽量转成 JPG，否则后续无法解码
        if ext in (".heic", ".heif"):
            converted = dst.with_suffix(".jpg")
            if _convert_heic(dst, converted):
                try:
                    dst.unlink()
                except Exception:
                    pass
                dst = converted
                ext = ".jpg"

        info = probe_media(dst)
    except Exception:
        dst.unlink(missing_ok=True)
        raise
    a = Asset(
        id=aid,
        name=Path(name).stem,
        kind=kind,
        path=to_rel(pid, dst),
        duration=float(info.get("duration") or 0.0) if kind != "image" else 0.0,
        width=int(info.get("width") or 0),
        height=int(info.get("height") or 0),
        fps=float(info.get("fps") or 0.0),
        has_audio=bool(info.get("has_audio")),
        size=dst.stat().st_size,
        created_at=time.time(),
    )
    # 缩略图
    try:
        tdir = thumb_dir(pid)
        tpath = tdir / f"{aid}.jpg"
        if kind == "image":
            make_thumbnail(dst, tpath, 320)
        elif kind == "video":
            make_thumbnail(dst, tpath, 320, at=max(0.1, min(1.0, a.duration / 3)))
        else:
            from .ffmpeg_utils import make_audio_waveform_thumb
            make_audio_waveform_thumb(dst, tpath)
        if tpath.exists():
            a.thumb = to_rel(pid, tpath)
            if kind in ("image", "video"):
                try:
                    from PIL import Image
                    from .vision import describe_image_local
                    with Image.open(tpath) as tim:
                        vres = describe_image_local(tim, filename=name, kind=kind, duration=a.duration)
                    if vres:
                        a.caption = vres.get("caption", "")
                        a.vision_meta = vres
                        if vres.get("tags"):
                            a.tags = list(dict.fromkeys((a.tags or []) + vres["tags"]))
                except Exception:
                    pass
    except Exception:
        pass
    # 图片用 PIL 补全宽高
    if kind == "image" and (a.width == 0 or a.height == 0):
        try:
            from PIL import Image
            with Image.open(dst) as im:
                a.width, a.height = im.size
        except Exception:
            pass
    return a


def cleanup_asset_files(pid: str, asset: Asset) -> None:
    for rel in (asset.path, asset.thumb):
        p = abs_path(pid, rel)
        if p and p.exists():
            try:
                p.unlink()
            except Exception:
                pass


def cleanup_orphan_temp_files(max_age_sec: float = 0.0) -> dict:
    """服务启动自愈清理：移除异常中断遗留的 render/work* 临时渲染目录与残留上传文件，永不触碰 output/ 与正式素材。"""
    from .config import DATA_DIR

    now = time.time()
    removed_dirs = 0
    removed_files = 0

    if PROJECTS_DIR.exists():
        for pdir in PROJECTS_DIR.iterdir():
            if not pdir.is_dir():
                continue
            rdir = pdir / "render"
            if rdir.exists():
                for w in rdir.glob("work*"):
                    try:
                        if max_age_sec > 0 and (now - w.stat().st_mtime) < max_age_sec:
                            continue
                        if w.is_dir():
                            shutil.rmtree(w, ignore_errors=True)
                            removed_dirs += 1
                        else:
                            w.unlink(missing_ok=True)
                            removed_files += 1
                    except OSError:
                        pass
            odir = pdir / "output"
            if odir.exists():
                for part in odir.glob(".*.part.mp4"):
                    try:
                        if max_age_sec <= 0 or (now - part.stat().st_mtime) >= max_age_sec:
                            part.unlink(missing_ok=True)
                            removed_files += 1
                    except OSError:
                        pass
            for tmp_p in pdir.glob("project.*.tmp"):
                try:
                    if max_age_sec <= 0 or (now - tmp_p.stat().st_mtime) >= max_age_sec:
                        tmp_p.unlink(missing_ok=True)
                        removed_files += 1
                except OSError:
                    pass

    av_dir = DATA_DIR / "avatars"
    if av_dir.exists():
        for up in av_dir.glob("_upload_*"):
            try:
                if max_age_sec <= 0 or (now - up.stat().st_mtime) >= max_age_sec:
                    up.unlink(missing_ok=True)
                    removed_files += 1
            except OSError:
                pass

    return {"removed_dirs": removed_dirs, "removed_files": removed_files}

