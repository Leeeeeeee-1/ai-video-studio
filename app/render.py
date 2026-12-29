"""渲染管线：TTS → 分镜裁剪 → 数字人 → 转场/字幕/标题/进度条/片头片尾 → 混音输出。"""
from __future__ import annotations

import concurrent.futures
import hashlib
import math
import os
import random
import re
import shutil
import subprocess
import time
import wave
from pathlib import Path, PureWindowsPath
from typing import Callable

import numpy as np
from PIL import Image

from . import bgm as bgm_lib
from . import cancel
from . import tts
from .avatar import AvatarStream
from .config import ffmpeg_exe, load_settings
from .ffmpeg_utils import probe_media, run
from .graphics import (  # noqa: F401 — re-exported for backward compatibility
    ASS_EVENT_HEADER,
    ASS_HEADER,
    FONT_PATH,
    _ass_color,
    _ass_time,
    _escape_ass,
    _font,
    _fontname,
    _hex_to_rgb,
    _wrap_cjk,
    build_ass,
    make_card,
    make_placeholder,
)
from .matcher import match_segments
from .models import Project, ScriptSegment, ThemeConfig
from .script_gen import split_sentences
from .store import abs_path, audio_dir, load_project, project_dir, project_lock, render_dir, save_project
from .themes import get_theme

FF = ffmpeg_exe()

# ffmpeg xfade 全部 58 种转场（实测自 ffmpeg 7.1）
XFADE_TRANSITIONS: tuple[str, ...] = (
    "fade", "wipeleft", "wiperight", "wipeup", "wipedown", "slideleft", "slideright",
    "slideup", "slidedown", "circlecrop", "rectcrop", "distance", "fadeblack",
    "fadewhite", "radial", "smoothleft", "smoothright", "smoothup", "smoothdown",
    "circleopen", "circleclose", "vertopen", "vertclose", "horzopen", "horzclose",
    "dissolve", "pixelize", "diagtl", "diagtr", "diagbl", "diagbr", "hlslice",
    "hrslice", "vuslice", "vdslice", "hblur", "fadegrays", "wipetl", "wipetr",
    "wipebl", "wipebr", "squeezeh", "squeezev", "zoomin", "fadefast", "fadeslow",
    "hlwind", "hrwind", "vuwind", "vdwind", "coverleft", "coverright", "coverup",
    "coverdown", "revealleft", "revealright", "revealup", "revealdown",
)
# 随机转场时优先使用观感自然的子集（避免 pixelize/squeeze 等过于花哨）
RANDOM_TRANSITIONS: tuple[str, ...] = (
    "fade", "fadeblack", "dissolve", "slideleft", "slideright", "slideup", "slidedown",
    "wipeleft", "wiperight", "smoothleft", "smoothright", "circleopen", "circleclose",
    "radial", "zoomin", "fadewhite", "diagtl", "diagbr", "horzopen", "vertopen",
)


# ----------------------------- 进度回调 -----------------------------

class Progress:
    def __init__(self, cb: Callable[[dict], None] | None = None):
        self.cb = cb
        self.p = 0.0
        self.stage = "准备中"
        self.detail = ""
        self.logs: list[str] = []

    def update(self, p: float, stage: str = "", detail: str = "", log: str | None = None):
        self.p = max(0.0, min(1.0, p))
        if stage:
            self.stage = stage
        self.detail = detail
        if log:
            self.logs.append(log)
        if self.cb:
            try:
                self.cb({"progress": round(self.p, 4), "stage": self.stage,
                         "detail": self.detail, "log": self.logs[-4:]})
            except Exception:
                pass


# ----------------------------- 音频工具 -----------------------------

def _read_wav_mono(path: Path) -> np.ndarray:
    with wave.open(str(path), "rb") as w:
        n = w.getnframes()
        raw = w.readframes(n)
        ch = w.getnchannels()
        sw = w.getsampwidth()
    if sw != 2:
        raise RuntimeError("仅支持 16bit wav")
    arr = np.frombuffer(raw, dtype=np.int16).astype(np.float32)
    if ch > 1:
        arr = arr.reshape(-1, ch).mean(axis=1)
    return arr


def _write_wav_mono(path: Path, data: np.ndarray, sr: int = 44100) -> None:
    data = np.clip(data, -32768, 32767).astype(np.int16)
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(sr)
        w.writeframes(data.tobytes())


# ----------------------------- 每句时长/留白 -----------------------------

PAD_HEAD = 0.14   # 实拍口播节奏：紧凑自然呼吸留白，避免 PPT 式冷场
PAD_TAIL = 0.18   # 句尾短促留白，衔接下一镜头

# 实拍电影感调色与微胶片颗粒（让不同来源素材呈现统一相机质感，消除生硬数码/幻灯片感）
CINEMATIC_GRADE = "eq=contrast=1.04:saturation=1.06:brightness=0.01,vignette=PI/7,noise=alls=3:allf=t+u"


# ----------------------------- 主流程 -----------------------------

def prepare_segments(project: Project, voice: str, rate: str,
                     progress: Progress, force_tts: bool = False) -> list[dict]:
    """文案拆句、并发配音、生成字幕块（相对句子）。无文案的粗剪分镜（duration 已定）跳过配音。"""
    import hashlib

    if not project.script.strip() and not project.segments:
        raise RuntimeError("文案为空：请先输入文案或生成文案")
    if project.segments:
        segs = [s.model_dump() for s in project.segments]
    else:
        segs = [{"id": f"seg{i:02d}", "text": t} for i, t in enumerate(split_sentences(project.script))]
    if not segs:
        raise RuntimeError("文案拆句后为空")
    adir = audio_dir(project.id)
    adir.mkdir(parents=True, exist_ok=True)

    todo: list[tuple[int, dict, str]] = []
    completed = 0
    total = max(1, len(segs))
    for i, s in enumerate(segs):
        s.setdefault("id", f"seg{i:02d}")
        s.setdefault("transition", (project.theme or {}).get("transition") or "natural")
        s.setdefault("effect", "zoom_in" if i % 3 == 0 else ("zoom_out" if i % 3 == 1 else "kenburns"))
        s.setdefault("title", "")
        s.setdefault("avatar", True)
        text = str(s.get("text") or "").strip()
        if not text:
            s["audio_path"] = None
            s["audio_duration"] = 0.0
            s["subtitle_chunks"] = []
            if float(s.get("duration") or 0) <= 0:
                s["duration"] = 3.0
            completed += 1
            progress.update(0.05 + 0.15 * completed / total, "配音", f"跳过静音分镜 {completed}/{total}")
            continue
        ap = abs_path(project.id, s.get("audio_path"))
        reusable = (not force_tts) and tts.audio_is_reusable(s, voice, rate) and bool(ap and ap.exists())
        if reusable:
            completed += 1
            progress.update(0.05 + 0.15 * completed / total, "配音", f"复用配音 {completed}/{total}")
            continue
        todo.append((i, s, text))

    cancel_ev = cancel.get_event()

    def _synth_one(item: tuple[int, dict, str]) -> tuple[int, dict, str]:
        idx, seg_dict, text = item
        with cancel.scoped_event(cancel_ev):
            cancel.check()
            r = tts.synthesize_segment(text, voice, rate, adir, f"{seg_dict['id']}_{int(time.time() * 1000) % 100000}")
            wav = Path(r["audio_path"])
            try:
                dst = adir / f"{hashlib.sha1(wav.read_bytes()).hexdigest()[:12]}.wav"
                if dst != wav:
                    wav.replace(dst)
                    wav = dst
            except Exception:
                pass
            return idx, {
                "audio_path": wav.relative_to(project_dir(project.id)).as_posix(),
                "audio_duration": r["duration"],
                "subtitle_chunks": r["chunks"],
                "audio_voice": voice,
                "audio_rate": rate,
            }, text

    if todo:
        workers = max(1, min(3, len(todo)))
        if workers == 1:
            idx, patch, text = _synth_one(todo[0])
            segs[idx].update(patch)
            completed += 1
            progress.update(0.05 + 0.15 * completed / total, "配音", f"完成 {completed}/{total} 句: {text[:18]}")
        else:
            with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
                futs = {pool.submit(_synth_one, item): item for item in todo}
                try:
                    for fut in concurrent.futures.as_completed(futs):
                        cancel.check()
                        idx, patch, text = fut.result()
                        segs[idx].update(patch)
                        completed += 1
                        progress.update(0.05 + 0.15 * completed / total, "配音", f"完成 {completed}/{total} 句: {text[:18]}")
                except Exception:
                    for f in futs:
                        f.cancel()
                    raise
    return segs


def _make_still_video(img: Image.Image, dst: Path, dur: float, W: int, H: int, FPS: int) -> None:
    """把静态图转成指定时长的视频片段。"""
    png = dst.with_suffix(".png")
    img.save(png)
    cmd = [FF, "-hide_banner", "-loglevel", "error", "-y", "-loop", "1", "-t", f"{dur:.3f}",
           "-i", str(png), "-vf", f"scale={W}:{H},setsar=1,fps={FPS}",
           "-t", f"{dur:.3f}", "-c:v", "libx264", "-preset", "veryfast", "-crf", "20",
           "-pix_fmt", "yuv420p", str(dst)]
    r = run(cmd, timeout=300)
    if r.returncode != 0 or not dst.exists():
        raise RuntimeError(f"静态片段生成失败: {r.stderr[-400:]}")


def _extract_ambient_audio(asset_path: Path, start: float, dur: float, dst_wav: Path) -> Path | None:
    """提取实拍视频的原声环境音（淡入淡出，供最终混音作为低音量实景底噪）。"""
    fade_out_st = max(0.0, dur - 0.15)
    cmd = [
        FF, "-hide_banner", "-loglevel", "error", "-y",
        "-ss", f"{max(0.0, start):.3f}", "-t", f"{dur:.3f}", "-i", str(asset_path),
        "-vn", "-af", f"afade=t=in:st=0:d=0.12,afade=t=out:st={fade_out_st:.3f}:d=0.15",
        "-ar", "44100", "-ac", "1", "-c:a", "pcm_s16le", str(dst_wav),
    ]
    try:
        r = run(cmd, timeout=180)
        if r.returncode == 0 and dst_wav.exists() and dst_wav.stat().st_size > 1000:
            return dst_wav
    except cancel.Cancelled:
        raise
    except Exception:
        pass
    dst_wav.unlink(missing_ok=True)
    return None


def _needs_blur_fill(asset_w: int, asset_h: int, target_w: int, target_h: int) -> bool:
    """当素材与目标画幅长宽比偏差 ≥1.55 倍（如竖屏素材进横屏或横屏进竖屏）时启用毛玻璃适配，避免暴力裁切主体。"""
    if asset_w <= 0 or asset_h <= 0 or target_w <= 0 or target_h <= 0:
        return False
    src_ar = asset_w / asset_h
    dst_ar = target_w / target_h
    return max(src_ar / dst_ar, dst_ar / src_ar) >= 1.55


def _render_segment_clip(asset_path: Path, kind: str, start: float, dur: float,
                         W: int, H: int, FPS: int, effect: str, dst: Path,
                         has_audio: bool = False, asset_dur: float = 0.0,
                         asset_w: int = 0, asset_h: int = 0,
                         lut_path: Path | None = None) -> Path | None:
    """把单个素材裁成统一规格：
    - 实拍视频：保留原生镜头运动 + 统一微电影调色/颗粒（不强加机械 zoompan），
      素材略短于口播时用轻微慢放（≤1.45x）或无缝循环替代静帧冻结，并提取原声环境音；
    - 静帧图片：施加自然手持微晃与缓动呼吸运镜 + 微胶片颗粒，消除幻灯片感；
    - 跨画幅素材（如竖拍进横屏）：自动采用柔焦毛玻璃背景 + 完整前景，避免裁掉主体或出现黑边；
    - 可选 3D `.cube` LUT 自动参考帧配色（lut_path），统一多机位/昼夜色温。
    """
    vf_core = (f"scale={W}:{H}:force_original_aspect_ratio=increase,"
               f"crop={W}:{H},setsar=1,fps={FPS}")
    pad = f"tpad=stop_mode=clone:stop_duration={max(0.0, dur):.3f}"
    loop_video = False
    slowmo_filter = ""
    if kind == "video":
        avail = max(0.0, asset_dur - start) if asset_dur > 0 else dur
        if 0.5 < avail < dur - 0.08:
            ratio = dur / avail
            if ratio <= 1.45:
                # 轻柔电影慢放，保持全程丝滑流动无静帧
                slowmo_filter = f"setpts={ratio:.4f}*PTS,"
            else:
                loop_video = True

    lut_filter = ""
    lut_cwd: Path | None = None
    if lut_path and lut_path.exists() and lut_path.stat().st_size > 100:
        lut_cwd = lut_path.parent
        lut_filter = f",lut3d=file='{lut_path.name}'"

    use_blur_fill = _needs_blur_fill(asset_w, asset_h, W, H)
    primary_fc: str | None = None
    primary_vf = ""
    if use_blur_fill:
        primary_fc = (
            f"[0:v]{slowmo_filter}split=2[bg][fg];"
            f"[bg]scale={W}:{H}:force_original_aspect_ratio=increase,crop={W}:{H},"
            f"gblur=sigma=24,eq=brightness=-0.10:saturation=0.92[b];"
            f"[fg]scale={W}:{H}:force_original_aspect_ratio=decrease[f];"
            f"[b][f]overlay=(W-w)/2:(H-h)/2,setsar=1,fps={FPS},{CINEMATIC_GRADE}{lut_filter},{pad}[vout]"
        )
    elif kind == "video":
        primary_vf = f"{slowmo_filter}{vf_core},{CINEMATIC_GRADE}{lut_filter},{pad}"
    else:
        if effect in ("zoom_in", "zoom_out", "kenburns"):
            primary_vf = _effect_filter(effect, W, H, FPS, dur, pad)
            if lut_filter:
                primary_vf = primary_vf.replace(f",{pad}", f"{lut_filter},{pad}")
        else:
            primary_vf = f"{vf_core},{CINEMATIC_GRADE}{lut_filter},{pad}"

    def _run(vf: str = "", fc: str | None = None):
        cmd = [FF, "-hide_banner", "-loglevel", "error", "-y"]
        if kind == "image":
            cmd += ["-loop", "1", "-t", f"{dur:.3f}", "-i", str(asset_path)]
        elif loop_video:
            cmd += ["-stream_loop", "-1", "-t", f"{dur:.3f}", "-i", str(asset_path)]
        else:
            cmd += ["-ss", f"{start:.3f}", "-t", f"{dur:.3f}", "-i", str(asset_path)]
        if fc:
            cmd += ["-filter_complex", fc, "-map", "[vout]"]
        else:
            cmd += ["-vf", vf]
        cmd += ["-t", f"{dur:.3f}", "-an", "-c:v", "libx264",
                "-preset", "veryfast", "-crf", "20", "-pix_fmt", "yuv420p", str(dst)]
        return run(cmd, cwd=lut_cwd, timeout=1200)

    def _valid() -> bool:
        return dst.exists() and dst.stat().st_size > 0 and abs(probe_media(dst).get("duration", 0.0) - dur) <= 0.15

    r = _run(vf=primary_vf, fc=primary_fc)
    if not (r.returncode == 0 and _valid()):
        # 兜底：去掉特效/调色重试
        r2 = _run(vf=f"{vf_core},{pad}")
        if r2.returncode != 0 or not _valid():
            raise RuntimeError(f"分镜裁剪失败: {r.stderr[-300:]} | {r2.stderr[-300:]}")

    if kind == "video" and has_audio:
        return _extract_ambient_audio(asset_path, start, dur, dst.with_suffix(".amb.wav"))
    return None


def _effect_filter(effect: str, W: int, H: int, FPS: int, dur: float, pad: str) -> str:
    """图片自然手持呼吸运镜（缓动缩放 + 轻微手持漂移 + 电影感颗粒，消除机械幻灯片感）。"""
    up_w, up_h = int(W * 1.28), int(H * 1.28)
    total_frames = max(1, int(round(max(0.5, dur) * FPS)))
    # 轻微手持呼吸抖动（约 ±0.6% 画面幅度，自然不晕）
    sway_y = f"sin(on*2*PI/{max(24, FPS * 3)})*ih*0.006"
    if effect == "zoom_in":
        zexpr = f"min(1.0+0.12*on/{total_frames},1.12)"
        xexpr = "iw/2-(iw/zoom/2)"
        yexpr = f"max(0,min(ih-ih/zoom,ih/2-(ih/zoom/2)+{sway_y}))"
    elif effect == "zoom_out":
        zexpr = f"max(1.12-0.12*on/{total_frames},1.0)"
        xexpr = "iw/2-(iw/zoom/2)"
        yexpr = f"max(0,min(ih-ih/zoom,ih/2-(ih/zoom/2)+{sway_y}))"
    else:
        zexpr = f"min(1.0+0.10*on/{total_frames},1.10)"
        xexpr = f"(iw-iw/zoom)*min(on/{total_frames},1.0)"
        yexpr = f"max(0,min(ih-ih/zoom,ih/2-(ih/zoom/2)+{sway_y}))"
    return (f"scale={up_w}:{up_h}:force_original_aspect_ratio=increase,crop={up_w}:{up_h},"
            f"setsar=1,fps={FPS},zoompan=z='{zexpr}':x='{xexpr}':y='{yexpr}':d=1:s={W}x{H}:fps={FPS},"
            f"{CINEMATIC_GRADE},{pad}")


def _mix_voice_track(placements: list[tuple[float, Path]], total_dur: float, dst: Path,
                     sr: int = 44100) -> None:
    total = int(math.ceil(total_dur * sr)) + sr // 2
    buf = np.zeros(total, dtype=np.float32)
    for start, p in placements:
        try:
            a = _read_wav_mono(p)
        except Exception:
            continue
        i0 = int(round(start * sr))
        i1 = min(total, i0 + len(a))
        if i1 > i0:
            buf[i0:i1] += a[: i1 - i0]
    _write_wav_mono(dst, buf, sr)


def _wav_duration(path: Path) -> float:
    """直接从 WAV 文件头读取时长，避免为每句配音额外启动 ffmpeg 子进程。"""
    try:
        with wave.open(str(path), "rb") as w:
            fr = w.getframerate()
            return w.getnframes() / fr if fr > 0 else 0.0
    except Exception:
        return float(probe_media(path).get("duration") or 0.0)


def _make_avatar_track(work: Path, dst: Path, theme: ThemeConfig, avatar_cfg: dict,
                       placements: list[tuple[float, Path]], total_dur: float, FPS: int,
                       full: bool, progress: Progress,
                       window: tuple[float, float] | None = None) -> None:
    """整段数字人素材：优先尝试可选云端高精口型引擎，失败或未配置时由本地多频段音素 3D/2D 引擎渲染 ProRes 4444。"""
    style = avatar_cfg.get("style", "professional")
    avatar_id = avatar_cfg.get("avatar_id") or None
    out_sz = int(theme.height * 0.62) if full else 360
    out_sz = max(220, min(1080, out_sz // 2 * 2))
    voice_full = work / "voice_full.wav"

    # 可选云端高精数字人驱动（SadTalker / MuseTalk / LivePortrait 自定义网关），异常自动无感回退本地 3D 引擎
    if avatar_id and str(avatar_cfg.get("provider") or "local_3d").strip().lower() not in ("", "local_3d", "local"):
        from .avatar_3d import try_render_cloud_avatar_track
        if try_render_cloud_avatar_track(avatar_id, voice_full, dst, out_sz, FPS, total_dur, avatar_cfg, work):
            progress.update(0.74, "数字人口播", "已完成云端高精数字人渲染")
            return

    if voice_full.exists():
        env, spread = tts.audio_viseme_features(voice_full, 0.04)
    else:
        env, spread = [], []
    speaking_ranges = [(st, st + _wav_duration(p)) for st, p in placements]
    stream = AvatarStream(style, out_sz, card_bg=True, fps=FPS, envelope=env,
                          step=0.04, speaking_ranges=speaking_ranges, avatar_id=avatar_id,
                          lip_spread=spread)
    n = int(math.ceil(total_dur * FPS))
    # 预生成透明帧
    from PIL import Image as _Image
    blank = _Image.new("RGBA", (out_sz, out_sz), (0, 0, 0, 0)).tobytes()
    cmd = [FF, "-hide_banner", "-loglevel", "error", "-y",
           "-f", "rawvideo", "-pix_fmt", "rgba", "-s", f"{out_sz}x{out_sz}", "-r", str(FPS),
           "-i", "-", "-c:v", "prores_ks", "-profile:v", "4444", "-pix_fmt", "yuva444p10le",
           "-vendor", "apl0", "-r", str(FPS), str(dst)]
    p = subprocess.Popen(cmd, stdin=subprocess.PIPE, stderr=subprocess.PIPE)
    cancelled = False
    try:
        for i in range(n):
            cancel.check()
            t = i / FPS
            in_win = window is None or (window[0] - 0.01 <= t <= window[1] + 0.01)
            if not in_win:
                p.stdin.write(blank)
            else:
                img = stream.frame_at(t)
                p.stdin.write(img.convert("RGBA").tobytes())
            if i % (FPS * 2) == 0:
                progress.update(0.68 + 0.06 * i / max(1, n), "数字人口播",
                                f"渲染数字人 {int(t)}/{int(total_dur)}s")
    except cancel.Cancelled:
        cancelled = True
        p.kill()
        raise
    finally:
        try:
            p.stdin.close()
        except Exception:
            pass
        err = p.stderr.read().decode("utf-8", errors="replace")
        rc = p.wait()
    if not cancelled and (rc != 0 or not dst.exists() or dst.stat().st_size == 0):
        raise RuntimeError(f"数字人渲染失败: {err[-400:]}")


def _extract_preview_frame(asset_path: Path, kind: str, start: float, W: int, H: int) -> Image.Image | None:
    """提取素材某一时刻的画面（用于前端预览帧）。"""
    import tempfile
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td) / "f.jpg"
        cmd = [FF, "-hide_banner", "-loglevel", "error", "-y"]
        if kind != "image":
            cmd += ["-ss", f"{max(0.0, start):.2f}"]
        cmd += ["-i", str(asset_path), "-frames:v", "1",
                "-vf", f"scale={W}:{H}:force_original_aspect_ratio=increase,crop={W}:{H}", str(tmp)]
        r = run(cmd, timeout=120)
        if r.returncode != 0 or not tmp.exists():
            return None
        try:
            with Image.open(tmp) as im:
                return im.convert("RGB").copy()
        except Exception:
            return None


def _assign_highlights(segs: list[dict], assets: list) -> None:
    """粗剪模式：从已选素材的高光片段依次填充分镜（无口播、无字幕）。"""
    pool: list[dict] = []
    for a in assets:
        if a.kind != "video":
            continue
        hl = (a.analysis or {}).get("highlights") or []
        for h in hl:
            if float(h.get("duration") or 0) >= 0.8:
                pool.append({"asset_id": a.id, "asset_start": float(h["start"]),
                             "duration": round(min(10.0, float(h["duration"])), 2),
                             "score": float(h.get("score") or 0.5)})
    if not pool:
        return
    pool.sort(key=lambda x: -x["score"])
    # 已有分镜数不足时补足到 6 个，并按高光覆盖
    for i, s in enumerate(segs):
        p = pool[i % len(pool)]
        s["asset_id"] = p["asset_id"]
        s["asset_start"] = p["asset_start"]
        s["duration"] = p["duration"]
        s["text"] = ""
        s["audio_path"] = None
        s["subtitle_chunks"] = []
        s["match_reason"] = f"粗剪高光({p['score']})"
        s["title"] = ""


def _prune_outputs(out_dir: Path, keep: int = 6, protect: set[Path] | None = None) -> None:
    """只保留最近 keep 个主成片 / keep 个混剪版本，防止 output 目录无限增长。

    protect 中的文件（当前项目引用的成片）永不删除。
    """
    protect = {p.resolve() for p in (protect or set())}
    try:
        main_vids = [p for p in out_dir.glob("final_*.mp4") if not re.search(r"_v\d+\.mp4$", p.name)]
        var_vids = [p for p in out_dir.glob("final_*_v*.mp4")]
        for group in (main_vids, var_vids):
            group.sort(key=lambda p: p.stat().st_mtime, reverse=True)
            for p in group[keep:]:
                if p.resolve() in protect:
                    continue
                p.unlink(missing_ok=True)
        # 封面跟随成片保留（同名时间戳），多余的删掉
        for p in out_dir.glob("cover_*.jpg"):
            ts = p.stem.split("_")[1] if "_" in p.stem else ""
            if ts and not any(ts in v.name for v in out_dir.glob("final_*.mp4")):
                p.unlink(missing_ok=True)
    except Exception:
        pass


def validate_target_duration(val) -> float:
    """校验单镜头显式目标时长：仅允许 0~300 秒有限数值（0 表示跟随配音时长）。"""
    if val is None or val == "":
        return 0.0
    try:
        d = float(val)
    except (TypeError, ValueError):
        raise ValueError(f"镜头时长无效：{val!r}")
    if not math.isfinite(d) or d < 0.0 or d > 300.0:
        raise ValueError(f"镜头时长必须在 0~300 秒之间，当前值：{val!r}")
    return round(d, 3)


def _build_atempo_filter(speed: float) -> str:
    """构建不改变音高的 FFmpeg atempo 滤镜链（单级范围 0.5~2.0）。"""
    sp = max(0.5, min(3.2, float(speed)))
    stages: list[str] = []
    while sp > 2.0 + 1e-6:
        stages.append("atempo=2.0")
        sp /= 2.0
    stages.append(f"atempo={sp:.4f}")
    return ",".join(stages)


def _fit_segment_audio_strict(pid: str, seg: dict, usable_sec: float) -> None:
    """严格节奏模式下：当单句配音超出镜头可用时长时，自动无变调微加速并对齐到 usable_sec。"""
    rel_ap = seg.get("audio_path")
    if not pid or not rel_ap:
        return
    src = abs_path(pid, rel_ap)
    if not src or not src.exists():
        return
    old_dur = float(seg.get("audio_duration") or _wav_duration(src) or 0.0)
    if old_dur <= usable_sec + 0.03 or usable_sec <= 0.15:
        return

    raw_ratio = old_dur / usable_sec
    # 最多加速到 2.15x 保持自然听感；若原句极端超长则加速后再做尾部 50ms 淡出裁切
    atempo_ratio = min(2.15, raw_ratio)
    fade_st = max(0.0, usable_sec - 0.05)
    af = f"{_build_atempo_filter(atempo_ratio)},atrim=0:{usable_sec:.3f},afade=t=out:st={fade_st:.3f}:d=0.05"
    sig = hashlib.sha1(f"{src.name}:{usable_sec:.3f}:{old_dur:.3f}".encode()).hexdigest()[:12]
    adir = audio_dir(pid)
    dst = adir / f"fit_{sig}.wav"
    if not dst.exists() or dst.stat().st_size == 0:
        rc = run([
            FF, "-hide_banner", "-loglevel", "error", "-y",
            "-i", str(src), "-af", af, "-ac", "1", "-ar", "24000", str(dst),
        ], timeout=60)
        if rc.returncode != 0 or not dst.exists() or dst.stat().st_size == 0:
            return
    new_dur = round(min(usable_sec, _wav_duration(dst) or usable_sec), 3)
    scale = (new_dur / old_dur) if old_dur > 0 else 1.0
    seg["audio_path"] = dst.relative_to(project_dir(pid)).as_posix()
    seg["audio_duration"] = new_dur
    if seg.get("subtitle_chunks"):
        new_chunks = []
        for ch in seg["subtitle_chunks"]:
            c0 = round(float(ch.get("start") or 0.0) * scale, 3)
            c1 = round(min(new_dur, max(c0 + 0.10, float(ch.get("end") or old_dur) * scale)), 3)
            if c0 < new_dur:
                new_chunks.append({**ch, "start": c0, "end": c1})
        seg["subtitle_chunks"] = new_chunks


def _apply_segment_durations(segs: list[dict], pid: str = "", timing_mode: str = "voice_complete") -> None:
    """计算每个分镜最终渲染时长：
    - voice_complete（默认）：max(留白 + 配音时长 + 留白, 显式目标时长)，保护口播完整
    - strict_rhythm（严格复刻）：当存在显式目标时长时严格锁定为 explicit_dur，并自动加速拟合超长配音
    """
    strict = (str(timing_mode or "").strip().lower() == "strict_rhythm")
    for s in segs:
        raw_target = s.get("target_duration")
        explicit_dur = validate_target_duration(raw_target if raw_target not in (None, "", 0, 0.0) else s.get("duration"))
        if str(s.get("text") or "").strip():
            if strict and explicit_dur > 0:
                usable_sec = max(0.20, explicit_dur - PAD_HEAD - PAD_TAIL)
                _fit_segment_audio_strict(pid, s, usable_sec)
                s["duration"] = round(explicit_dur, 3)
            else:
                voice_dur = PAD_HEAD + float(s.get("audio_duration") or 2.0) + PAD_TAIL
                s["duration"] = round(max(voice_dur, explicit_dur), 3) if explicit_dur > 0 else round(voice_dur, 3)
        else:
            s["duration"] = round(explicit_dur if explicit_dur > 0 else 3.0, 3)


def _auto_match_segments(segs: list[dict], assets: list) -> set[str]:
    """为缺少/失效素材的分镜自动匹配素材（保留有效的手动选择与 mg:* 代码动效镜），返回有效素材 id 集合。"""
    from .motion_graphics import is_mg_asset

    valid_ids = {a.id for a in assets}
    unmatched = [
        dict(s) for s in segs
        if s.get("asset_id") not in valid_ids and not is_mg_asset(s.get("asset_id"))
    ]
    if unmatched:
        matched = match_segments(unmatched, assets)
        mi = 0
        for s in segs:
            if s.get("asset_id") not in valid_ids and not is_mg_asset(s.get("asset_id")):
                m = matched[mi]
                mi += 1
                s["asset_id"] = m.get("asset_id")
                s["asset_start"] = float(m.get("asset_start") or 0.0)
                s["match_reason"] = m.get("match_reason", "")
                s["keywords"] = m.get("keywords", [])
    return valid_ids


def render_project(project: Project, progress: Progress | None = None,
                   quality: str = "standard", mode: str = "full",
                   force_tts: bool = False, variant: int | None = None,
                   save: bool = True, prune: bool = True,
                   before_commit=None) -> dict:
    """渲染项目成片。

    variant 不为 None 时进入“混剪变体”模式：随机转场/随机画面效果/随机 BGM
    （用 variant 作随机种子保证可复现），工作目录与输出文件名按变体区分。
    """
    progress = progress or Progress()
    pid = project.id
    settings = load_settings()
    theme = get_theme(project.theme_id, project.theme)
    avatar_cfg = {**settings.get("avatar", {}), **(project.avatar or {})}
    W, H, FPS = int(theme.width), int(theme.height), int(project.settings.get("fps") or settings["output"]["fps"])
    if mode == "preview":
        r = 0.5
        W = int(W * r) // 2 * 2
        H = int(H * r) // 2 * 2
        FPS = 24
    rng = random.Random(7919 + variant) if variant is not None else random.Random()

    rdir = render_dir(pid)
    work = rdir / (f"work_v{variant}" if variant is not None else "work")
    # 每次渲染前清空上次的中间文件（片段/数字人/字幕），避免磁盘无限增长
    if work.exists():
        shutil.rmtree(work, ignore_errors=True)
    work.mkdir(parents=True, exist_ok=True)
    try:
        return _render_project_in_work(
            project, progress, quality, mode, force_tts, variant, save,
            theme, avatar_cfg, W, H, FPS, rng, work, prune=prune,
            before_commit=before_commit,
        )
    finally:
        shutil.rmtree(work, ignore_errors=True)


def _render_project_in_work(
    project: Project, progress: Progress, quality: str, mode: str,
    force_tts: bool, variant: int | None, save: bool,
    theme: ThemeConfig, avatar_cfg: dict, W: int, H: int, FPS: int,
    rng: random.Random, work: Path, prune: bool = True,
    before_commit=None,
) -> dict:
    pid = project.id

    # 1) 配音
    progress.update(0.02, "配音", "准备文案与配音")
    voice = project.voice or "zh-CN-XiaoxiaoNeural"
    rate = project.voice_rate or "+0%"
    segs = prepare_segments(project, voice, rate, progress, force_tts=force_tts)
    _apply_segment_durations(
        segs, pid=pid,
        timing_mode=str((project.settings or {}).get("timing_mode") or "voice_complete"),
    )

    # 2) 分镜匹配（保留有效的用户手动选择，缺失的自动匹配）
    progress.update(0.22, "分镜匹配", "按文案语义匹配素材")
    valid_ids = _auto_match_segments(segs, project.assets)

    # 粗剪模式：无文案且分镜未指定素材时，按高光片段顺序排布
    if not project.script.strip() and not any(s.get("asset_id") in valid_ids for s in segs):
        _assign_highlights(segs, project.assets)

    # 3) 片头
    clips: list[dict] = []
    intro_dur = 1.8
    has_content = any(str(s.get("text") or "").strip() for s in segs)
    intro_added = bool(theme.intro and has_content)
    if intro_added:
        ic = make_card(theme, theme.intro_title or project.topic or project.name,
                       subtitle=theme.intro_sub or "AI 文案 · 智能配音 · 自动剪辑",
                       badge=theme.intro_badge or "AUTO VIDEO", kind="intro")
        _make_still_video(ic, work / "intro.mp4", intro_dur, W, H, FPS)
        clips.append({"path": work / "intro.mp4", "duration": intro_dur, "transition": "none",
                      "audio_path": None, "is_card": True})

    # 4) 分镜裁剪（并发编码，显著缩短多镜头渲染耗时；先按顺序消费 rng 保证混剪种子可复现）
    from . import color_grade, motion_graphics

    total_seg = len(segs)
    asset_map = {a.id: a for a in project.assets}
    color_ref_id = str((project.settings or {}).get("color_ref_asset_id") or "").strip()
    color_ref_asset = asset_map.get(color_ref_id) if color_ref_id else None
    color_ref_path = abs_path(pid, color_ref_asset.path) if color_ref_asset else None
    color_strength = float((project.settings or {}).get("color_match_strength") or 0.78)
    lut_cache_dir = project_dir(pid) / "luts"

    seg_tasks: list[tuple[int, dict, object, Path, Path | None, float]] = []
    variant_archetypes = (
        (("zoom_in", "zoom_in", "kenburns"), ("fade", "wipeleft", "smoothleft")),
        (("zoom_out", "kenburns", "zoom_out"), ("dissolve", "slideright", "smoothright")),
        (("kenburns", "zoom_in", "zoom_out"), ("slideleft", "circleopen", "fadeblack")),
    )
    for i, s in enumerate(segs):
        dur = float(s["duration"])
        if variant is not None:
            # 混剪变体：按变体分配差异化运镜流派与转场组合（快推流 / 电影缓拉流 / 动感混排流）
            eff_pool, tr_pool = variant_archetypes[int(variant) % len(variant_archetypes)]
            s["effect"] = eff_pool[(i + rng.randint(0, 1)) % len(eff_pool)]
            s["transition"] = tr_pool[i % len(tr_pool)] if i > 0 else "none"
        asset = asset_map.get(s.get("asset_id"))
        apath = abs_path(pid, asset.path) if asset else None
        clip_path = work / f"seg_{i:02d}.mp4"
        seg_tasks.append((i, s, asset, clip_path, apath, dur))

    cancel_ev = cancel.get_event()

    def _render_one_seg(task: tuple[int, dict, object, Path, Path | None, float]) -> tuple[int, dict]:
        i, s, asset, clip_path, apath, dur = task
        with cancel.scoped_event(cancel_ev):
            cancel.check()
            amb_wav: Path | None = None
            aid_raw = str(s.get("asset_id") or "")
            if motion_graphics.is_mg_asset(aid_raw):
                motion_graphics.render_mg_clip(
                    aid_raw, str(s.get("text") or ""), str(s.get("title") or ""),
                    theme, clip_path, dur, W, H, FPS,
                )
            elif asset and apath and apath.exists():
                lut_file: Path | None = None
                if (
                    color_ref_asset is not None
                    and color_ref_path is not None
                    and color_ref_path.exists()
                    and asset.id != color_ref_asset.id
                ):
                    lut_file = color_grade.build_cached_match_lut(
                        color_ref_path, color_ref_asset.kind,
                        apath, asset.kind,
                        lut_cache_dir,
                        src_at_sec=float(s.get("asset_start") or 0.5),
                        strength=color_strength,
                    )
                amb_wav = _render_segment_clip(
                    apath, asset.kind, float(s.get("asset_start") or 0.0), dur,
                    W, H, FPS, s.get("effect") or "none", clip_path,
                    has_audio=bool(getattr(asset, "has_audio", False)),
                    asset_dur=float(getattr(asset, "duration", 0.0) or 0.0),
                    asset_w=int(getattr(asset, "width", 0) or 0),
                    asset_h=int(getattr(asset, "height", 0) or 0),
                    lut_path=lut_file,
                )
            else:
                _make_still_video(make_placeholder(theme, s["text"]), clip_path, dur, W, H, FPS)
            return i, {
                "path": clip_path,
                "duration": dur,
                "transition": s.get("transition") or theme.transition,
                "audio_path": s.get("audio_path"),
                "ambient_path": amb_wav,
                "is_card": False,
            }

    max_workers = max(1, min(4, total_seg, os.cpu_count() or 2))
    seg_clips: list[dict | None] = [None] * total_seg
    completed = 0
    if max_workers == 1:
        for task in seg_tasks:
            idx_i, clip_info = _render_one_seg(task)
            seg_clips[idx_i] = clip_info
            completed += 1
            progress.update(0.28 + 0.30 * completed / max(1, total_seg), "剪辑分镜",
                            f"已完成 {completed}/{total_seg} 镜: {task[1]['text'][:16]}")
    else:
        with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as pool:
            futs = {pool.submit(_render_one_seg, t): t for t in seg_tasks}
            try:
                for fut in concurrent.futures.as_completed(futs):
                    cancel.check()
                    idx_i, clip_info = fut.result()
                    seg_clips[idx_i] = clip_info
                    completed += 1
                    progress.update(0.28 + 0.30 * completed / max(1, total_seg), "剪辑分镜",
                                    f"已完成 {completed}/{total_seg} 镜: {futs[fut][1]['text'][:16]}")
            except Exception:
                for f in futs:
                    f.cancel()
                raise
    clips.extend([c for c in seg_clips if c is not None])

    # 5) 片尾
    outro_dur = 2.0
    if theme.outro:
        oc = make_card(theme, theme.outro_text or "谢谢观看", subtitle=theme.watermark or project.name,
                       cta=theme.outro_cta or "点赞 · 收藏 · 关注", kind="outro")
        _make_still_video(oc, work / "outro.mp4", outro_dur, W, H, FPS)
        clips.append({"path": work / "outro.mp4", "duration": outro_dur,
                      "transition": rng.choice(RANDOM_TRANSITIONS) if variant is not None else theme.transition,
                      "audio_path": None, "ambient_path": None, "is_card": True})

    # 混剪变体：按变体序号轮换内置 BGM 保证各版本配乐不撞曲（除非显式关闭 BGM）
    if variant is not None and theme.bgm != "none":
        scene_hint = (project.settings or {}).get("scene") or ""
        picked = bgm_lib.resolve_track(None, rng=rng, scene=scene_hint, variant=variant)
        if picked:
            theme.bgm = picked.name
            theme.bgm_volume = float(theme.bgm_volume or 0.15)

    # 6) 时间轴 + xfade 事件（实拍自然剪辑：以直切为主、偶发 0.16s 柔和叠化，告别 PPT 式慢转场）
    xfade_events: list[tuple[int, float, float]] = []
    timeline_len = 0.0
    for i, c in enumerate(clips):
        trans = c.get("transition") or "natural"
        if i == 0 or trans in ("none", "cut", "", None):
            td = 0.0
        elif trans == "natural":
            # 实拍节奏：大部分镜间利落直切，每 3 镜点缀一次 0.16s 柔和叠化
            if i % 3 == 0:
                c["transition"] = "dissolve"
                td = 0.16
            else:
                td = 0.0
        else:
            td = 0.22
        if i == 0:
            c["start"] = 0.0
            timeline_len = c["duration"]
        elif td > 0 and c["duration"] > td * 2 and clips[i - 1]["duration"] > td * 2:
            off = round(timeline_len - td, 3)
            xfade_events.append((i, off, td))
            c["start"] = off
            timeline_len = timeline_len + c["duration"] - td
        else:
            c["start"] = round(timeline_len, 3)
            timeline_len = timeline_len + c["duration"]
    total_dur = round(timeline_len, 3)

    # 配音摆位（每句起点 = clip 起点 + PAD_HEAD）与实拍原声环境音摆位
    placements: list[tuple[float, Path]] = []
    ambient_placements: list[tuple[float, Path]] = []
    seg_timeline: list[dict] = []
    clip_i = 1 if intro_added else 0
    for s in segs:
        c = clips[clip_i]
        ap = abs_path(pid, s.get("audio_path"))
        if ap and ap.exists():
            placements.append((c["start"] + PAD_HEAD, ap))
        amb = c.get("ambient_path")
        if amb and Path(amb).exists():
            ambient_placements.append((c["start"], Path(amb)))
        seg_timeline.append({
            "id": s["id"], "text": s["text"], "start": round(c["start"] + PAD_HEAD, 2),
            "clip_start": c["start"], "duration": round(s["duration"], 2),
            "asset_id": s.get("asset_id"), "asset_start": s.get("asset_start", 0.0),
            "audio_duration": s.get("audio_duration", 0.0),
        })
        clip_i += 1

    # 7) 配音总轨 + 实拍环境音总轨
    progress.update(0.60, "混音", "拼接配音与实拍环境音轨")
    voice_wav = work / "voice_full.wav"
    _mix_voice_track(placements, total_dur, voice_wav)
    ambient_wav: Path | None = None
    if ambient_placements:
        ambient_wav = work / "ambient_full.wav"
        _mix_voice_track(ambient_placements, total_dur, ambient_wav)

    # 8) 数字人素材（只在正片分镜窗内显示，不压片头/片尾卡）
    avatar_mov: Path | None = None
    avatar_full = bool(theme.avatar_fullscreen or avatar_cfg.get("fullscreen"))
    use_avatar = bool(theme.show_avatar and avatar_cfg.get("enabled", True))
    av_window = (seg_timeline[0]["clip_start"], seg_timeline[-1]["clip_start"] + seg_timeline[-1]["duration"]) if seg_timeline else (0.0, 0.0)
    if use_avatar:
        progress.update(0.68, "数字人口播", "渲染数字人动画（口型同步）")
        avatar_mov = work / "avatar.mov"
        _make_avatar_track(work, avatar_mov, theme, avatar_cfg, placements, total_dur, FPS,
                           avatar_full, progress, av_window)

    # 9) ASS 字幕/标题/水印（告别每镜重复大标题条：仅渲染显式指定的分镜标题，或无片头卡时的开场电影感叠字）
    progress.update(0.76, "字幕排版", "生成字幕与标题")
    events: list[dict] = []
    if not intro_added and theme.title_style != "none" and (theme.intro_title or "").strip():
        events.append({
            "start": 0.25,
            "end": min(total_dur, 2.45),
            "style": "Title",
            "text": theme.intro_title.strip()[:22],
        })
    for st in seg_timeline:
        seg = next((x for x in segs if x["id"] == st["id"]), None)
        base_t = st["start"]
        for ch in (seg or {}).get("subtitle_chunks") or []:
            events.append({
                "start": base_t + float(ch["start"]),
                "end": min(total_dur, base_t + float(ch["end"])),
                "style": "Default",
                "text": ch["text"],
            })
        if theme.title_style != "none":
            ttl = (seg or {}).get("title", "").strip()
            if ttl:
                events.append({
                    "start": st["clip_start"] + 0.25,
                    "end": min(total_dur, st["clip_start"] + 2.4),
                    "style": "Title",
                    "text": ttl,
                })
    if theme.watermark:
        events.append({"start": 0.0, "end": total_dur, "style": "Mono", "text": theme.watermark})
    ass_path = work / "subs.ass"
    ass_path.write_text(build_ass(theme, events), encoding="utf-8")

    # 10) 最终合成
    progress.update(0.80, "合成输出", "合成画面/转场/字幕/人声闪避混音")
    out_dir = project_dir(pid) / "output"
    out_dir.mkdir(exist_ok=True)
    ts = time.time_ns()
    suffix = f"_v{variant}" if variant is not None else ""
    out_path = out_dir / f"final_{ts}{suffix}.mp4"
    cover_path = out_dir / f"cover_{ts}{suffix}.jpg"
    scene = (project.settings or {}).get("scene") or ""
    voice_enhance = str((project.settings or {}).get("voice_enhance") or "studio")
    avg_shot = (sum(float(s.get("duration") or 2.5) for s in segs) / len(segs)) if (segs and not scene) else 0.0
    _final_compose(clips, xfade_events, avatar_mov, avatar_full, theme, voice_wav,
                   ass_path, work, out_path, total_dur, W, H, FPS, quality, pid,
                   rng=rng, ambient_wav=ambient_wav, scene=scene, avg_shot_sec=avg_shot,
                   voice_enhance=voice_enhance)
    # 11) 生成并校验封面（必须先于项目提交；失败时清理本次候选成片并抛错，保留旧成片）
    try:
        ss = min(total_dur * 0.35, max(0.2, total_dur - 0.3))
        rc_cov = run([FF, "-hide_banner", "-loglevel", "error", "-y", "-ss", f"{ss:.2f}", "-i", str(out_path),
                      "-frames:v", "1", "-vf", "scale=640:-2", str(cover_path)], timeout=120)
        if rc_cov.returncode != 0 or not cover_path.exists() or cover_path.stat().st_size == 0:
            raise RuntimeError(f"封面提取失败: {(rc_cov.stderr or '')[-200:]}")
        from PIL import Image as _PILImage
        with _PILImage.open(cover_path) as _cim:
            _cim.verify()
    except cancel.Cancelled:
        out_path.unlink(missing_ok=True)
        cover_path.unlink(missing_ok=True)
        raise
    except Exception as e:
        out_path.unlink(missing_ok=True)
        cover_path.unlink(missing_ok=True)
        raise RuntimeError(f"封面生成失败：{e}") from e

    cancel.check()

    # 12) 写回项目（混剪变体不覆盖项目主成片；提交前调用 before_commit 防止与取消竞态，同步更新 output_srt）
    if save and variant is None:
        from .subtitles import build_srt_text
        try:
            if before_commit is not None:
                before_commit()
            seg_models = [ScriptSegment(**s) for s in segs]
            srt_snapshot = build_srt_text(seg_models, seg_timeline)
            with project_lock(pid):
                fresh = load_project(pid)
                fresh.segments = seg_models
                fresh.output = out_path.relative_to(project_dir(pid)).as_posix()
                fresh.output_duration = round(total_dur, 2)
                fresh.output_srt = srt_snapshot
                fresh.version = (fresh.version or 0) + 1
                fresh.settings = {**(fresh.settings or {}), "timeline": seg_timeline}
                save_project(fresh)
        except Exception:
            out_path.unlink(missing_ok=True)
            cover_path.unlink(missing_ok=True)
            raise

    if prune:
        fresh_proj = load_project(pid) if (save and variant is None) else project
        protect = collect_protected_outputs(pid, fresh_proj, extra={out_path, cover_path})
        _prune_outputs(out_dir, keep=6, protect=protect)

    progress.update(1.0, "完成", f"输出: {out_path.name}")
    return {
        "output": str(out_path),
        "cover": str(cover_path),
        "duration": round(total_dur, 2),
        "resolution": f"{W}x{H}",
        "segments": len(segs),
        "size": out_path.stat().st_size,
        "timeline": seg_timeline,
        "variant": variant,
    }


def resolve_variant_output(pid: str, raw_output: str | Path | None) -> Path | None:
    """将混剪输出路径（相对路径、文件名或迁移前的历史绝对路径）统一解析到当前项目 output 目录内。"""
    if not raw_output:
        return None
    raw_str = str(raw_output).strip()
    if not raw_str:
        return None
    # PureWindowsPath 在任意宿主系统上都能识别两种分隔符。只使用文件名。
    name = PureWindowsPath(raw_str).name
    if not name or name in (".", "..") or "/" in name or "\\" in name:
        return None
    out_dir = (project_dir(pid) / "output").resolve()
    cand = (out_dir / name).resolve()
    if cand.parent != out_dir:
        return None
    return cand


def collect_protected_outputs(pid: str, project: Project | None = None,
                              extra: set[Path] | None = None) -> set[Path]:
    """收集当前项目正在引用的全部受保护输出文件（主成片、对应封面、全部历史混剪变体及 extra）。"""
    protect: set[Path] = set(extra or set())
    if project is None:
        try:
            project = load_project(pid)
        except Exception:
            project = None
    if project is not None:
        out_dir = project_dir(pid) / "output"
        if project.output:
            cur = abs_path(pid, project.output)
            if cur and cur.exists():
                protect.add(cur)
                stem = cur.stem
                if stem.startswith("final_"):
                    cov = out_dir / f"cover_{stem[6:]}.jpg"
                    if cov.exists():
                        protect.add(cov)
        for v in (project.settings or {}).get("variants") or []:
            if isinstance(v, dict) and v.get("output"):
                vp = resolve_variant_output(pid, v["output"])
                if vp and vp.exists():
                    protect.add(vp)
    return protect


def prune_variant_outputs(pid: str, variants: list[dict], project_output: str | None = None) -> None:
    """在混剪项目保存成功后清理历史旧输出，严格保护本次全部成功变体与当前项目引用文件。"""
    out_dir = project_dir(pid) / "output"
    if not out_dir.exists():
        return
    extra: set[Path] = set()
    succeeded_count = 0
    for x in variants:
        if x.get("output"):
            succeeded_count += 1
            vp = resolve_variant_output(pid, x["output"])
            if vp and vp.exists():
                extra.add(vp)
    if project_output:
        cur = abs_path(pid, project_output)
        if cur and cur.exists():
            extra.add(cur)
    protect = collect_protected_outputs(pid, extra=extra)
    _prune_outputs(out_dir, keep=max(6, succeeded_count), protect=protect)


def _build_variant_candidate(base_candidate: Project, variant_idx: int, total_variants: int) -> Project:
    """为第 variant_idx 版混剪构造差异化素材排布：
    - V0 保留最佳语义匹配主排布；
    - V1+ 在多素材项目上轮换 B-roll 顺序/备选素材，在长视频素材上错开高光时间窗，确保各版本画面显著不同。
    """
    var_proj = base_candidate.model_copy(deep=True)
    if variant_idx <= 0:
        return var_proj

    visual_assets = [a for a in var_proj.assets if a.kind in ("image", "video")]
    if not visual_assets:
        return var_proj
    visual_ids = [a.id for a in visual_assets]
    asset_map = {a.id: a for a in visual_assets}

    for si, seg_m in enumerate(var_proj.segments):
        seg_dur = float(seg_m.duration or 2.0)
        if len(visual_ids) >= 2:
            cur_id = seg_m.asset_id
            base_pos = visual_ids.index(cur_id) if cur_id in visual_ids else si
            new_id = visual_ids[(base_pos + variant_idx) % len(visual_ids)]
            seg_m.asset_id = new_id
            rot_asset = asset_map.get(new_id)
            if rot_asset and rot_asset.kind == "video" and float(rot_asset.duration or 0.0) > seg_dur + 0.8:
                max_st = max(0.1, float(rot_asset.duration) - seg_dur - 0.1)
                hls = [
                    h for h in ((rot_asset.analysis or {}).get("highlights") or [])
                    if float(h.get("start") or 0.0) <= max_st
                ]
                if len(hls) >= 2:
                    seg_m.asset_start = round(float(hls[(si + variant_idx) % len(hls)]["start"]), 2)
                else:
                    step = max(0.8, max_st / max(2, total_variants))
                    seg_m.asset_start = round(((variant_idx * step) + si * 0.4) % max_st, 2)
            else:
                seg_m.asset_start = 0.0
        else:
            only_a = visual_assets[0]
            if only_a.kind == "video" and float(only_a.duration or 0.0) > seg_dur + 0.8:
                max_st = max(0.1, float(only_a.duration) - seg_dur - 0.1)
                step = max(0.8, max_st / max(2, total_variants))
                seg_m.asset_start = round((float(seg_m.asset_start or 0.0) + variant_idx * step) % max_st, 2)
    return var_proj


def render_variants(project: Project, count: int = 3, quality: str = "fast",
                    mode: str = "preview", progress: Progress | None = None,
                    prune: bool = True) -> dict:
    """批量混剪：同一套文案/配音，按变体轮换素材切入点+运镜流派+转场+不撞曲 BGM 生成 count 个高差异化版本。

    不提前覆写项目磁盘上的主成片分镜；当 prune=False 时由调用方在项目保存成功后统一清理。
    """
    progress = progress or Progress()
    progress.update(0.02, "准备", "准备文案、配音与分镜")
    voice = project.voice or "zh-CN-XiaoxiaoNeural"
    rate = project.voice_rate or "+0%"
    segs = prepare_segments(project, voice, rate, progress, force_tts=False)
    _apply_segment_durations(
        segs, pid=project.id,
        timing_mode=str((project.settings or {}).get("timing_mode") or "voice_complete"),
    )
    _auto_match_segments(segs, project.assets)

    # 仅在内存候选副本上挂载分镜，避免混剪失败或保存失败污染主成片分镜
    candidate = project.model_copy(deep=True)
    candidate.segments = [ScriptSegment(**s) for s in segs]

    pdir = project_dir(project.id).resolve()
    variants: list[dict] = []
    for v in range(count):
        p = progress
        p.update(0.15 + 0.8 * v / max(1, count), "混剪", f"生成第 {v + 1}/{count} 版")
        try:
            def cb(info: dict, base=v):
                p.update(0.15 + 0.8 * (base + info.get("progress", 0)) / max(1, count),
                         info.get("stage", ""), f"第 {base + 1}/{count} 版 · {info.get('detail', '')}")
            var_proj = _build_variant_candidate(candidate, v, count)
            # 批次渲染期间暂不清理输出目录，防止后生成的版本误删本批次前几个版本（P1-03）
            r = render_project(var_proj, Progress(cb), quality=quality, mode=mode,
                               variant=v, save=False, prune=False)
            out_p = Path(r["output"]).resolve()
            try:
                rel_out = out_p.relative_to(pdir).as_posix()
            except ValueError:
                rel_out = f"output/{out_p.name}"
            variants.append({"index": v, "output": rel_out, "duration": r["duration"],
                             "size": r["size"], "resolution": r["resolution"]})
        except cancel.Cancelled:
            raise
        except Exception as e:
            variants.append({"index": v, "error": str(e)[:300]})

    succeeded = [x for x in variants if x.get("output")]
    failed = [x for x in variants if x.get("error")]

    if not succeeded:
        first_err = failed[0]["error"] if failed else "未知错误"
        raise RuntimeError(f"批量混剪全部失败（0/{count} 成功）：{first_err}")

    if prune:
        prune_variant_outputs(project.id, variants, project.output)

    p.update(1.0, "完成", f"已生成 {len(succeeded)}/{count} 个版本")
    return {
        "variants": variants,
        "succeeded": len(succeeded),
        "failed": len(failed),
        "partial": len(failed) > 0,
    }


CHUNK_MAX_INPUTS = 10
CHUNK_TRIGGER_THRESHOLD = 14


def _premerge_clip_chunks(
    clips: list[dict],
    xfade_events: list[tuple[int, float, float]],
    work: Path,
    W: int,
    H: int,
    FPS: int,
    rng: random.Random,
) -> tuple[list[dict], list[tuple[int, float, float]]]:
    """长视频分段合成保护：当镜头数超过 CHUNK_TRIGGER_THRESHOLD 时，按每组 10 镜预合并为高画质中间块，
    严格保持全局时间轴切点与跨块 xfade 偏移零误差，防止超长滤镜图内存暴涨。
    """
    cur_clips = list(clips)
    cur_xfades = list(xfade_events)
    pass_no = 0
    while len(cur_clips) > CHUNK_TRIGGER_THRESHOLD:
        xmap = {i: (off, td) for i, off, td in cur_xfades}
        next_clips: list[dict] = []
        next_xfades: list[tuple[int, float, float]] = []
        for chunk_idx, s_idx in enumerate(range(0, len(cur_clips), CHUNK_MAX_INPUTS)):
            cancel.check()
            sub = cur_clips[s_idx : s_idx + CHUNK_MAX_INPUTS]
            if chunk_idx > 0 and s_idx in xmap:
                b_off, b_td = xmap[s_idx]
                next_xfades.append((chunk_idx, b_off, b_td))
            if len(sub) == 1:
                next_clips.append(dict(sub[0]))
                continue

            t0 = float(sub[0].get("start") or 0.0)
            chunk_dur = round((float(sub[-1].get("start") or 0.0) + float(sub[-1]["duration"])) - t0, 3)
            c_inputs: list[str] = []
            c_fc: list[str] = []
            for lk, c in enumerate(sub):
                c_inputs += ["-i", str(c["path"])]
                c_fc.append(
                    f"[{lk}:v]scale={W}:{H}:force_original_aspect_ratio=increase,crop={W}:{H},"
                    f"setsar=1,fps={FPS},format=yuv420p,settb=AVTB,setpts=PTS-STARTPTS[cv{lk}]"
                )
            cur_lbl = "cv0"
            for lk in range(1, len(sub)):
                g_idx = s_idx + lk
                if g_idx in xmap:
                    off, td = xmap[g_idx]
                    local_off = max(0.0, round(off - t0, 3))
                    trans = sub[lk].get("transition") or "dissolve"
                    if trans in ("random", "auto") or trans not in XFADE_TRANSITIONS:
                        trans = rng.choice(RANDOM_TRANSITIONS) if trans in ("random", "auto") else "dissolve"
                    out_lbl = f"cx{lk}"
                    c_fc.append(
                        f"[{cur_lbl}][cv{lk}]xfade=transition={trans}:duration={td:.3f}:offset={local_off:.3f},"
                        f"settb=AVTB[{out_lbl}]"
                    )
                    cur_lbl = out_lbl
                else:
                    out_lbl = f"cj{lk}"
                    c_fc.append(f"[{cur_lbl}][cv{lk}]concat=n=2:v=1:a=0,settb=AVTB[{out_lbl}]")
                    cur_lbl = out_lbl

            chunk_path = work / f"chunk_p{pass_no}_{chunk_idx:02d}.mp4"
            cmd = [FF, "-hide_banner", "-loglevel", "error", "-y"] + c_inputs + [
                "-filter_complex", ";".join(c_fc),
                "-map", f"[{cur_lbl}]",
                "-an", "-c:v", "libx264", "-preset", "ultrafast", "-crf", "17", "-pix_fmt", "yuv420p",
                "-t", f"{chunk_dur:.3f}", str(chunk_path),
            ]
            r = run(cmd, cwd=work, timeout=1800)
            if r.returncode != 0 or not chunk_path.exists() or chunk_path.stat().st_size == 0:
                raise RuntimeError(f"长视频分段预合并失败(chunk {chunk_idx}): {(r.stderr or '')[-500:]}")
            next_clips.append({
                "path": chunk_path,
                "duration": chunk_dur,
                "start": t0,
                "transition": sub[0].get("transition") or "dissolve",
                "is_card": False,
            })
        cur_clips = next_clips
        cur_xfades = next_xfades
        pass_no += 1
    return cur_clips, cur_xfades


def _final_compose(clips: list[dict], xfade_events: list[tuple[int, float, float]],
                   avatar_mov: Path | None, avatar_full: bool, theme: ThemeConfig,
                   voice_wav: Path, ass_path: Path, work: Path, out_path: Path,
                   total_dur: float, W: int, H: int, FPS: int, quality: str,
                   pid: str, rng: random.Random | None = None,
                   ambient_wav: Path | None = None, scene: str = "",
                   avg_shot_sec: float = 0.0, voice_enhance: str = "studio") -> None:
    """最终合成：超长分镜自动分块预合并 + xfade 转场 + 数字人叠加 + 进度条 + ASS 字幕 + 实拍环境音 + 人声闪避混音。"""
    rng = rng or random.Random()
    if len(clips) > CHUNK_TRIGGER_THRESHOLD:
        clips, xfade_events = _premerge_clip_chunks(clips, xfade_events, work, W, H, FPS, rng)
    settings = load_settings()
    inputs: list[str] = []
    idx = 0
    clip_inputs = []
    for c in clips:
        inputs += ["-i", str(c["path"])]
        clip_inputs.append(idx)
        idx += 1
    av_i = None
    if avatar_mov and avatar_mov.exists():
        inputs += ["-i", str(avatar_mov)]
        av_i = idx
        idx += 1
    bgm_i = None
    bgm_path = None
    bgm_disabled = (theme.bgm == "none")
    # 主题里可写项目内路径（bgm/xxx.mp3）、内置曲目名（output001.mp3 / auto / random）或 "none"（显式关闭）
    if theme.bgm and not bgm_disabled:
        if theme.bgm in ("random", "auto") or theme.bgm.startswith("output"):
            bgm_path = bgm_lib.resolve_track(theme.bgm, rng=rng, scene=scene, avg_shot_sec=avg_shot_sec)
        else:
            bgm_path = abs_path(pid, theme.bgm)
    # 设置里开启“自动配乐”且未显式关闭 BGM 时，按场景与镜头节奏自动从内置曲库选一首
    if not bgm_disabled and not (bgm_path and bgm_path.exists()):
        st = settings.get("bgm", {})
        if st.get("auto"):
            bgm_path = bgm_lib.resolve_track(st.get("track") or "auto", rng=rng, scene=scene, avg_shot_sec=avg_shot_sec)
            if bgm_path:
                theme.bgm_volume = float(st.get("volume", theme.bgm_volume) or theme.bgm_volume)
    if bgm_path and bgm_path.exists():
        inputs += ["-stream_loop", "-1", "-i", str(bgm_path)]
        bgm_i = idx
        idx += 1
    amb_i = None
    if ambient_wav and ambient_wav.exists() and ambient_wav.stat().st_size > 1000:
        inputs += ["-i", str(ambient_wav)]
        amb_i = idx
        idx += 1
    voice_i = idx
    inputs += ["-i", str(voice_wav)]
    idx += 1
    bar_i = None
    bar_h = max(4, int(H * 0.008))
    if theme.show_progress:
        r, g, b = _hex_to_rgb(theme.accent)
        inputs += ["-f", "lavfi", "-i",
                   f"color=c=0x{r:02X}{g:02X}{b:02X}:s={W}x{bar_h}:r={FPS}:d={total_dur:.3f}"]
        bar_i = idx
        idx += 1

    fc: list[str] = []
    for k, ci in enumerate(clip_inputs):
        fc.append(f"[{ci}:v]scale={W}:{H}:force_original_aspect_ratio=increase,crop={W}:{H},"
                  f"setsar=1,fps={FPS},format=yuv420p,settb=AVTB,setpts=PTS-STARTPTS[v{k}]")
    # xfade / concat 链（统一 AVTB timebase，确保直切 concat 与叠化 xfade 混排永不冲突）
    cur = "v0"
    xmap = {i: (off, td) for i, off, td in xfade_events}
    for k in range(1, len(clips)):
        if k in xmap:
            off, td = xmap[k]
            trans = clips[k].get("transition") or "dissolve"
            if trans in ("random", "auto") or trans not in XFADE_TRANSITIONS:
                trans = rng.choice(RANDOM_TRANSITIONS) if trans in ("random", "auto") else "dissolve"
            outl = f"x{k}"
            fc.append(f"[{cur}][v{k}]xfade=transition={trans}:duration={td:.3f}:offset={off:.3f},settb=AVTB[{outl}]")
            cur = outl
        else:
            outl = f"j{k}"
            fc.append(f"[{cur}][v{k}]concat=n=2:v=1:a=0,settb=AVTB[{outl}]")
            cur = outl
    vlabel = cur

    # 数字人叠加
    if av_i is not None:
        if avatar_full:
            # 全屏：铺满画面高度（超出部分居中裁切），背景压暗提升字幕可读性
            fc.append(f"[{av_i}:v]scale={W}:{H}:force_original_aspect_ratio=increase,"
                      f"crop={W}:{H},scale=trunc(iw/2)*2:trunc(ih/2)*2,format=rgba[av]")
            fc.append(f"[{vlabel}]drawbox=x=0:y=0:w=iw:h=ih:color=black@0.22:t=fill[bgv]")
            fc.append("[bgv][av]overlay=x=(W-w)/2:y=(H-h)/2:format=auto:shortest=0[avv]")
            vlabel = "avv"
        else:
            asz = int(H * float(theme.avatar_size or 0.32))
            asz = max(120, min(H - 16, asz)) // 2 * 2
            margin = max(16, int(H * 0.035))
            pos = theme.avatar_position or "right-bottom"
            ox = {"left-bottom": f"{margin}", "left-top": f"{margin}",
                  "right-top": f"W-w-{margin}", "center": "(W-w)/2"}.get(pos, f"W-w-{margin}")
            # 底部位置的数字人让开字幕条
            sub_clear = int(H * 0.13) if theme.sub_position == "bottom" else 0
            oy = f"{margin}" if pos in ("left-top", "right-top") else f"H-h-{margin + sub_clear}"
            fc.append(f"[{av_i}:v]scale={asz}:{asz}:flags=lanczos,format=rgba[av]")
            fc.append(f"[{vlabel}][av]overlay=x={ox}:y={oy}:format=auto:shortest=0[avv]")
            vlabel = "avv"

    # 进度条：底部滑动的强调色细条（随时间推进）
    if bar_i is not None and total_dur > 0:
        fc.append(f"[{bar_i}:v]format=rgba,colorchannelmixer=aa=0.9[barsrc]")
        fc.append(f"[{vlabel}][barsrc]overlay=x='-W+W*t/{max(0.001, total_dur):.3f}':y=H-h:format=auto:shortest=1[barv]")
        vlabel = "barv"

    # 字幕烧录
    fc.append(f"[{vlabel}]subtitles={ass_path.name},format=yuv420p[vsub]")
    # 片头微淡入 + 片尾微淡出（实拍风轻柔过渡）
    fade_in = min(float(theme.fade_in or 0), 0.5)
    fade_out = min(float(theme.fade_out or 0), 0.8)
    fades = []
    if fade_in > 0:
        fades.append(f"fade=t=in:st=0:d={fade_in:.2f}")
    if fade_out > 0:
        fades.append(f"fade=t=out:st={max(0.0, total_dur - fade_out):.2f}:d={fade_out:.2f}")
    if fades:
        fc.append(f"[vsub]{','.join(fades)}[vout]")
        vlabel = "vout"
    else:
        vlabel = "vsub"

    # 音频：一键修音预设（棚录近麦 / 去闷增清晰 / 强力降噪 / 播客磁性 / 原始）+ 实拍环境音 + 侧链闪避
    from . import audio_enhance

    vo_fx = audio_enhance.build_voice_filter_chain(voice_enhance)
    vo_chain = (
        f"[{voice_i}:a]{vo_fx},"
        f"volume={float(theme.voice_volume):.3f},apad=whole_dur={total_dur:.3f},atrim=0:{total_dur:.3f}"
    )
    bed_labels: list[str] = []
    if bgm_i is not None:
        fc.append(
            f"[{bgm_i}:a]aformat=sample_rates=44100:channel_layouts=stereo,"
            f"volume={float(theme.bgm_volume):.3f},"
            f"afade=t=in:st=0:d=0.8,afade=t=out:st={max(0.0, total_dur - 1.0):.2f}:d=1.0,"
            f"atrim=0:{total_dur:.3f}[bgm]"
        )
        bed_labels.append("bgm")
    if amb_i is not None:
        fc.append(
            f"[{amb_i}:a]aformat=sample_rates=44100:channel_layouts=stereo,"
            f"volume=0.14,apad=whole_dur={total_dur:.3f},atrim=0:{total_dur:.3f}[amb]"
        )
        bed_labels.append("amb")

    if bed_labels:
        if len(bed_labels) == 2:
            fc.append("[bgm][amb]amix=inputs=2:duration=longest:dropout_transition=0:normalize=0[bed_raw]")
            bed_src = "bed_raw"
        else:
            bed_src = bed_labels[0]
        fc.append(f"{vo_chain},aformat=sample_rates=44100:channel_layouts=stereo,asplit=2[vo_mix][vo_sc]")
        fc.append(f"[{bed_src}][vo_sc]sidechaincompress=threshold=0.03:ratio=4:attack=20:release=250[bed_duck]")
        fc.append(
            f"[vo_mix][bed_duck]amix=inputs=2:duration=longest:dropout_transition=0:normalize=0,"
            f"loudnorm=I=-16:TP=-1.5:LRA=9,atrim=0:{total_dur:.3f}[aout]"
        )
    else:
        fc.append(f"{vo_chain},loudnorm=I=-16:TP=-1.5:LRA=9,atrim=0:{total_dur:.3f}[aout]")

    crf = {"fast": 26, "standard": 21, "high": 17}.get(quality, 21)
    preset = {"fast": "veryfast", "standard": "veryfast", "high": "medium"}.get(quality, "veryfast")
    # 先写临时文件，成功后再原子改名：取消/失败不会留下半成品 mp4 被当成成片
    tmp_out = out_path.with_name(f".{out_path.stem}.part.mp4")
    cmd = [FF, "-hide_banner", "-loglevel", "error", "-y"] + inputs + [
        "-filter_complex", ";".join(fc),
        "-map", f"[{vlabel}]", "-map", "[aout]",
        "-c:v", "libx264", "-preset", preset, "-crf", str(crf), "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-b:a", "192k", "-ar", "44100",
        "-t", f"{total_dur:.3f}", "-movflags", "+faststart", str(tmp_out),
    ]
    try:
        r = run(cmd, cwd=work, timeout=7200)
        if r.returncode != 0 or not tmp_out.exists() or tmp_out.stat().st_size == 0:
            raise RuntimeError(f"最终合成失败: {r.stderr[-1500:]}")
        tmp_out.replace(out_path)
    finally:
        try:
            tmp_out.unlink(missing_ok=True)
        except Exception:
            pass
