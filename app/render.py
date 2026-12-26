"""渲染管线：TTS → 分镜裁剪 → 数字人 → 转场/字幕/标题/进度条/片头片尾 → 混音输出。"""
from __future__ import annotations

import math
import random
import re
import shutil
import subprocess
import time
import wave
from pathlib import Path
from typing import Callable

import numpy as np
from PIL import Image, ImageDraw, ImageFont

from . import bgm as bgm_lib
from . import cancel
from . import tts
from .avatar import AvatarStream
from .config import find_cjk_font, ffmpeg_exe, load_settings
from .ffmpeg_utils import probe_media, run
from .matcher import match_segments
from .models import Project, ScriptSegment, ThemeConfig
from .script_gen import split_sentences
from .store import abs_path, audio_dir, load_project, project_dir, project_lock, render_dir, save_project
from .themes import get_theme

FF = ffmpeg_exe()
FONT_PATH = find_cjk_font() or ""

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


def _font(size: int) -> ImageFont.FreeTypeFont:
    try:
        if FONT_PATH:
            return ImageFont.truetype(FONT_PATH, size)
    except Exception:
        pass
    return ImageFont.load_default()


def _hex_to_rgb(h: str) -> tuple[int, int, int]:
    h = (h or "#000000").strip().lstrip("#")
    if len(h) == 8:
        h = h[:6]
    if len(h) == 3:
        h = "".join(c * 2 for c in h)
    try:
        return tuple(int(h[i:i + 2], 16) for i in (0, 2, 4))  # type: ignore
    except Exception:
        return (0, 0, 0)


def _ass_color(hex_color: str, alpha: int = 0) -> str:
    """ASS 颜色 &HAABBGGRR（alpha 0 不透明，255 全透明）。"""
    r, g, b = _hex_to_rgb(hex_color)
    return f"&H{alpha:02X}{b:02X}{g:02X}{r:02X}"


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


# ----------------------------- 卡片/占位图 -----------------------------

def _wrap_cjk(text: str, max_chars: int) -> list[str]:
    max_chars = max(1, max_chars)
    out, line = [], ""
    for ch in text:
        if ch == "\n":
            out.append(line)
            line = ""
            continue
        line += ch
        if len(line) >= max_chars:
            out.append(line)
            line = ""
    if line:
        out.append(line)
    return out or [""]


def make_card(theme: ThemeConfig, title: str, subtitle: str = "", badge: str = "",
              cta: str = "", kind: str = "intro") -> Image.Image:
    """生成片头/片尾卡片（RGB 图像）。"""
    W, H = theme.width, theme.height
    bg = _hex_to_rgb(theme.bg)
    acc = _hex_to_rgb(theme.accent)
    txt = _hex_to_rgb(theme.text_color)
    # 纵向渐变底（NumPy 向量化生成）
    top = np.array([min(255, int(c * 1.35 + 14)) for c in bg], dtype=np.float32)
    bot = np.array(bg, dtype=np.float32)
    f = np.linspace(0.0, 1.0, max(1, H), dtype=np.float32)[:, None]
    grad = (top * (1.0 - f) + bot * f).astype(np.uint8)
    arr = np.broadcast_to(grad[:, None, :], (H, W, 3)).copy()
    img = Image.fromarray(arr, mode="RGB")
    # 装饰圆（叠加半透明）
    deco = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    dd = ImageDraw.Draw(deco)
    dd.ellipse([int(W * 0.62), int(-H * 0.35), int(W * 1.35), int(H * 0.65)], fill=(*acc, 44))
    dd.ellipse([int(-W * 0.25), int(H * 0.62), int(W * 0.35), int(H * 1.4)], fill=(*acc, 28))
    img = Image.alpha_composite(img.convert("RGBA"), deco).convert("RGB")
    d = ImageDraw.Draw(img)

    base = min(W, H)
    title_size = int(base * (0.085 if kind == "intro" else 0.075))
    tfont = _font(title_size)
    max_chars = max(6, int(W * 0.82 / (title_size * 1.02)))
    lines = _wrap_cjk(title, max_chars)
    line_h = int(title_size * 1.32)
    total_h = line_h * len(lines)
    y = (H - total_h) // 2 - int(base * 0.05)
    for ln in lines:
        tw = d.textlength(ln, font=tfont)
        x = (W - tw) // 2
        d.text((x + 3, y + 4), ln, font=tfont, fill=(0, 0, 0))
        d.text((x, y), ln, font=tfont, fill=txt)
        y += line_h
    # 强调短线
    bar_w = int(base * 0.12)
    by = y + int(base * 0.02)
    d.rounded_rectangle([(W - bar_w) // 2, by, (W + bar_w) // 2, by + max(6, int(base * 0.012))],
                        radius=4, fill=acc)
    if subtitle:
        sfont = _font(int(base * 0.038))
        ys = by + int(base * 0.05)
        for ln in _wrap_cjk(subtitle, max(10, int(W * 0.8 / (base * 0.04)))):
            tw = d.textlength(ln, font=sfont)
            d.text(((W - tw) // 2, ys), ln, font=sfont, fill=txt)
            ys += int(base * 0.055)
    if badge:
        bfont = _font(int(base * 0.026))
        tw = d.textlength(badge, font=bfont)
        pad = int(base * 0.014)
        bx0, by0 = (W - tw) // 2 - pad, int(base * 0.10)
        d.rounded_rectangle([bx0, by0, bx0 + tw + pad * 2, by0 + int(base * 0.052)], radius=20, fill=acc)
        d.text(((W - tw) // 2, by0 + int(base * 0.010)), badge, font=bfont, fill=(255, 255, 255))
    if cta:
        cfont = _font(int(base * 0.042))
        tw = d.textlength(cta, font=cfont)
        cy = H - int(base * 0.17)
        pad_x, pad_y = int(base * 0.045), int(base * 0.014)
        d.rounded_rectangle([(W - tw) // 2 - pad_x, cy - pad_y,
                             (W + tw) // 2 + pad_x, cy + int(base * 0.06) + pad_y],
                            radius=int(base * 0.045), fill=acc)
        d.text(((W - tw) // 2, cy), cta, font=cfont, fill=(255, 255, 255))
    return img


def make_placeholder(theme: ThemeConfig, text: str) -> Image.Image:
    """无匹配素材时的占位画面。"""
    W, H = theme.width, theme.height
    bg = _hex_to_rgb(theme.bg)
    acc = _hex_to_rgb(theme.accent)
    txt = _hex_to_rgb(theme.text_color)
    img = Image.new("RGB", (W, H), bg)
    deco = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    dd = ImageDraw.Draw(deco)
    dd.ellipse([int(W * 0.55), int(-H * 0.45), int(W * 1.3), int(H * 0.75)], fill=(*acc, 40))
    img = Image.alpha_composite(img.convert("RGBA"), deco).convert("RGB")
    d = ImageDraw.Draw(img)
    base = min(W, H)
    f = _font(int(base * 0.058))
    lines = _wrap_cjk(text, max(8, int(W * 0.8 / (base * 0.062))))[:3]
    y = (H - len(lines) * int(base * 0.078)) // 2
    for ln in lines:
        tw = d.textlength(ln, font=f)
        d.text(((W - tw) // 2, y), ln, font=f, fill=txt)
        y += int(base * 0.078)
    return img


# ----------------------------- ASS 字幕 -----------------------------

ASS_HEADER = """[Script Info]
ScriptType: v4.00+
PlayResX: {w}
PlayResY: {h}
WrapStyle: 0
ScaledBorderAndShadow: yes

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
"""
ASS_EVENT_HEADER = """
[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""

_FONT_NAME_CACHE: str | None = None


def _fontname() -> str:
    global _FONT_NAME_CACHE
    if _FONT_NAME_CACHE:
        return _FONT_NAME_CACHE
    name = "Hiragino Sans GB"
    low = Path(FONT_PATH).name.lower() if FONT_PATH else ""
    if "hiragino" in low:
        name = "Hiragino Sans GB"
    elif "heiti" in low:
        name = "Heiti SC"
    elif "pingfang" in low:
        name = "PingFang SC"
    elif "songti" in low:
        name = "Songti SC"
    elif "noto" in low:
        name = "Noto Sans CJK SC"
    elif "arial unicode" in low:
        name = "Arial Unicode MS"
    _FONT_NAME_CACHE = name
    return name


def _ass_time(t: float) -> str:
    t = max(0.0, t)
    h = int(t // 3600)
    m = int((t % 3600) // 60)
    s = t % 60
    return f"{h}:{m:02d}:{s:05.2f}"


def _escape_ass(text: str) -> str:
    return text.replace("\\", "\\\\").replace("{", "\\{").replace("}", "\\}").replace("\n", "\\N")


def build_ass(theme: ThemeConfig, events: list[dict]) -> str:
    """events: [{start, end, style, text}]；style 为 Default/Title/Mono/Big。"""
    W, H = theme.width, theme.height
    base = min(W, H)
    sub_size = int(theme.sub_size * (base / 720))
    title_size = int(theme.title_size * (base / 720))
    sub_align = {"bottom": 2, "middle": 5, "top": 8}.get(theme.sub_position, 2)
    m_v = int(base * 0.06)
    styles = [
        # Default: 白字 + 半透明底条（BorderStyle=3）
        f"Style: Default,{_fontname()},{sub_size},{_ass_color(theme.sub_color)},&H000000FF,"
        f"{_ass_color(theme.sub_bg, 0)},&H00000000,-1,0,0,0,100,100,0,0,3,"
        f"{int(sub_size * 0.30)},0,{sub_align},{m_v},{m_v},{int(base * 0.075)},1",
        # Title: 标题文字（左上角强调色粗体条底）
        f"Style: Title,{_fontname()},{title_size},{_ass_color(theme.text_color)},&H000000FF,"
        f"{_ass_color(theme.accent, 0)},&H00000000,-1,0,0,0,100,100,1,0,3,"
        f"{int(title_size * 0.40)},0,7,{int(base * 0.05)},{int(base * 0.05)},{int(base * 0.075)},1",
        # Mono: 水印/角标
        f"Style: Mono,{_fontname()},{int(base * 0.024)},{_ass_color('#FFFFFF', 120)},&H000000FF,"
        f"&H00000000,&H00000000,0,0,0,0,100,100,1,0,1,1,0,9,{int(base * 0.04)},{int(base * 0.04)},"
        f"{int(base * 0.03)},1",
        # Big: 占位大字
        f"Style: Big,{_fontname()},{int(base * 0.06)},{_ass_color(theme.text_color)},&H000000FF,"
        f"&H00000000,&H00000000,-1,0,0,0,100,100,1,0,1,2,0,5,40,40,40,1",
    ]
    head = ASS_HEADER.format(w=W, h=H) + "\n".join(styles) + ASS_EVENT_HEADER
    ev_lines = []
    for e in events:
        if not e.get("text"):
            continue
        st = e.get("style", "Default")
        ev_lines.append(
            f"Dialogue: 0,{_ass_time(e['start'])},{_ass_time(e['end'])},{st},,0,0,0,,"
            f"{_escape_ass(e['text'])}"
        )
    return head + "\n".join(ev_lines) + "\n"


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

PAD_HEAD = 0.50   # 每句配音开始前的留白（给转场和呼吸）
PAD_TAIL = 0.30   # 配音结束到下一句的留白


# ----------------------------- 主流程 -----------------------------

def prepare_segments(project: Project, voice: str, rate: str,
                     progress: Progress, force_tts: bool = False) -> list[dict]:
    """文案拆句、配音、生成字幕块（相对句子）。无文案的粗剪分镜（duration 已定）跳过配音。"""
    if not project.script.strip() and not project.segments:
        raise RuntimeError("文案为空：请先输入文案或生成文案")
    if project.segments:
        segs = [s.model_dump() for s in project.segments]
    else:
        segs = [{"id": f"seg{i:02d}", "text": t} for i, t in enumerate(split_sentences(project.script))]
    if not segs:
        raise RuntimeError("文案拆句后为空")
    adir = audio_dir(project.id)
    for i, s in enumerate(segs):
        s.setdefault("id", f"seg{i:02d}")
        s.setdefault("transition", (project.theme or {}).get("transition") or "fade")
        s.setdefault("effect", "zoom_in" if i % 3 == 0 else ("zoom_out" if i % 3 == 1 else "kenburns"))
        s.setdefault("title", "")
        s.setdefault("avatar", True)
        text = str(s.get("text") or "").strip()
        if not text:
            # 粗剪分镜：无配音，使用已有时长
            s["audio_path"] = None
            s["audio_duration"] = 0.0
            s["subtitle_chunks"] = []
            if float(s.get("duration") or 0) <= 0:
                s["duration"] = 3.0
            progress.update(0.05 + 0.15 * (i + 1) / len(segs), "配音", f"跳过静音分镜 {i + 1}/{len(segs)}")
            continue
        ap = abs_path(project.id, s.get("audio_path"))
        reusable = (not force_tts) and tts.audio_is_reusable(s, voice, rate) and bool(ap and ap.exists())
        if reusable:
            progress.update(0.05 + 0.15 * (i + 1) / len(segs), "配音", f"复用配音 {i + 1}/{len(segs)}")
            continue
        progress.update(0.05 + 0.15 * i / len(segs), "配音",
                        f"合成第 {i + 1}/{len(segs)} 句: {text[:18]}")
        r = tts.synthesize_segment(text, voice, rate, adir, s["id"])
        s["audio_path"] = str(Path(r["audio_path"]).relative_to(project_dir(project.id)))
        s["audio_duration"] = r["duration"]
        s["subtitle_chunks"] = r["chunks"]
        s["audio_voice"] = voice
        s["audio_rate"] = rate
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


def _render_segment_clip(asset_path: Path, kind: str, start: float, dur: float,
                         W: int, H: int, FPS: int, effect: str, dst: Path) -> None:
    """把单个素材裁成统一规格 + 画面效果；素材不足时补帧克隆，保证片段时长精确等于 dur。"""
    vf_core = (f"scale={W}:{H}:force_original_aspect_ratio=increase,"
               f"crop={W}:{H},setsar=1,fps={FPS}")
    pad = f"tpad=stop_mode=clone:stop_duration={max(0.0, dur):.3f}"
    effect_vf = _effect_filter(effect, W, H, FPS, pad) if effect in ("zoom_in", "zoom_out", "kenburns") else None

    def _run(vf: str):
        cmd = [FF, "-hide_banner", "-loglevel", "error", "-y"]
        if kind == "image":
            cmd += ["-loop", "1", "-t", f"{dur:.3f}", "-i", str(asset_path)]
        else:
            cmd += ["-ss", f"{start:.3f}", "-t", f"{dur:.3f}", "-i", str(asset_path)]
        cmd += ["-vf", vf, "-t", f"{dur:.3f}", "-an", "-c:v", "libx264",
                "-preset", "veryfast", "-crf", "20", "-pix_fmt", "yuv420p", str(dst)]
        return run(cmd, timeout=1200)

    def _valid() -> bool:
        return dst.exists() and dst.stat().st_size > 0 and abs(probe_media(dst).get("duration", 0.0) - dur) <= 0.15

    r = _run(effect_vf or f"{vf_core},{pad}")
    if r.returncode == 0 and _valid():
        return
    # 兜底：去掉效果重试
    r2 = _run(f"{vf_core},{pad}")
    if r2.returncode != 0 or not _valid():
        raise RuntimeError(f"分镜裁剪失败: {r.stderr[-300:]} | {r2.stderr[-300:]}")


def _effect_filter(effect: str, W: int, H: int, FPS: int, pad: str) -> str:
    """Ken Burns / 推拉效果滤镜链（先放大 1.25 倍避免 zoompan 边缘抖动）。"""
    up_w, up_h = int(W * 1.25), int(H * 1.25)
    if effect == "zoom_in":
        zexpr, xexpr, yexpr = "min(1.0+0.12*on/(24*5),1.12)", "iw/2-(iw/zoom/2)", "ih/2-(ih/zoom/2)"
    elif effect == "zoom_out":
        zexpr, xexpr, yexpr = "max(1.12-0.12*on/(24*5),1.0)", "iw/2-(iw/zoom/2)", "ih/2-(ih/zoom/2)"
    else:
        zexpr, xexpr, yexpr = "min(1.0+0.10*on/(24*5),1.10)", "iw/4", "ih/2-(ih/zoom/2)"
    return (f"scale={up_w}:{up_h}:force_original_aspect_ratio=increase,crop={up_w}:{up_h},"
            f"setsar=1,fps={FPS},zoompan=z='{zexpr}':x='{xexpr}':y='{yexpr}':d=1:s={W}x{H}:fps={FPS},{pad}")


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
    """整段数字人素材：ProRes 4444 带 alpha，口型由配音振幅驱动；窗口外输出透明帧。"""
    style = avatar_cfg.get("style", "professional")
    out_sz = int(theme.height * 0.62) if full else 360
    out_sz = max(220, min(1080, out_sz // 2 * 2))
    env = tts.audio_envelope(work / "voice_full.wav", 0.04) if (work / "voice_full.wav").exists() else []
    speaking_ranges = [(st, st + _wav_duration(p)) for st, p in placements]
    stream = AvatarStream(style, out_sz, card_bg=True, fps=FPS, envelope=env,
                          step=0.04, speaking_ranges=speaking_ranges)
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


def _apply_segment_durations(segs: list[dict]) -> None:
    """有文案的镜头时长 = 留白 + 配音时长 + 留白；无文案镜头沿用原时长（默认 3s）。"""
    for s in segs:
        if str(s.get("text") or "").strip():
            s["duration"] = round(PAD_HEAD + float(s.get("audio_duration") or 2.0) + PAD_TAIL, 3)
        else:
            s["duration"] = round(float(s.get("duration") or 3.0), 3)


def _auto_match_segments(segs: list[dict], assets: list) -> set[str]:
    """为缺少/失效素材的分镜自动匹配素材（保留有效的手动选择），返回有效素材 id 集合。"""
    valid_ids = {a.id for a in assets}
    unmatched = [dict(s) for s in segs if s.get("asset_id") not in valid_ids]
    if unmatched:
        matched = match_segments(unmatched, assets)
        mi = 0
        for s in segs:
            if s.get("asset_id") not in valid_ids:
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
                   save: bool = True) -> dict:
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
            theme, avatar_cfg, W, H, FPS, rng, work,
        )
    finally:
        shutil.rmtree(work, ignore_errors=True)


def _render_project_in_work(
    project: Project, progress: Progress, quality: str, mode: str,
    force_tts: bool, variant: int | None, save: bool,
    theme: ThemeConfig, avatar_cfg: dict, W: int, H: int, FPS: int,
    rng: random.Random, work: Path,
) -> dict:
    pid = project.id

    # 1) 配音
    progress.update(0.02, "配音", "准备文案与配音")
    voice = project.voice or "zh-CN-XiaoxiaoNeural"
    rate = project.voice_rate or "+0%"
    segs = prepare_segments(project, voice, rate, progress, force_tts=force_tts)
    _apply_segment_durations(segs)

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

    # 4) 分镜裁剪
    total_seg = len(segs)
    for i, s in enumerate(segs):
        dur = float(s["duration"])
        asset = next((a for a in project.assets if a.id == s.get("asset_id")), None)
        clip_path = work / f"seg_{i:02d}.mp4"
        progress.update(0.28 + 0.30 * i / total_seg, "剪辑分镜",
                        f"裁剪第 {i + 1}/{total_seg} 镜: {s['text'][:16]}")
        if variant is not None:
            # 混剪变体：随机转场 + 随机画面效果（用 variant 作种子，可复现）
            s["transition"] = rng.choice(RANDOM_TRANSITIONS)
            s["effect"] = rng.choice(["zoom_in", "zoom_out", "kenburns", "kenburns"])
        apath = abs_path(pid, asset.path) if asset else None
        if asset and apath and apath.exists():
            _render_segment_clip(apath, asset.kind, float(s.get("asset_start") or 0.0), dur,
                                 W, H, FPS, s.get("effect") or "none", clip_path)
        else:
            _make_still_video(make_placeholder(theme, s["text"]), clip_path, dur, W, H, FPS)
        clips.append({"path": clip_path, "duration": dur,
                      "transition": s.get("transition") or theme.transition,
                      "audio_path": s.get("audio_path"), "is_card": False})

    # 5) 片尾
    outro_dur = 2.0
    if theme.outro:
        oc = make_card(theme, theme.outro_text or "谢谢观看", subtitle=theme.watermark or project.name,
                       cta=theme.outro_cta or "点赞 · 收藏 · 关注", kind="outro")
        _make_still_video(oc, work / "outro.mp4", outro_dur, W, H, FPS)
        clips.append({"path": work / "outro.mp4", "duration": outro_dur,
                      "transition": rng.choice(RANDOM_TRANSITIONS) if variant is not None else theme.transition,
                      "audio_path": None, "is_card": True})

    # 混剪变体：每版随机配一首内置 BGM（除非显式关闭 BGM）
    if variant is not None and theme.bgm != "none":
        picked = bgm_lib.resolve_track(None, rng=rng)
        if picked:
            theme.bgm = picked.name
            theme.bgm_volume = float(theme.bgm_volume or 0.15)

    # 6) 时间轴 + xfade 事件（转场重叠计入时间轴，避免片段错位）
    xfade_events: list[tuple[int, float, float]] = []
    timeline_len = 0.0
    for i, c in enumerate(clips):
        trans = c.get("transition") or "fade"
        td = 0.0 if i == 0 or trans in ("none", "", None) else 0.40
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

    # 配音摆位（每句起点 = clip 起点 + PAD_HEAD）
    placements: list[tuple[float, Path]] = []
    seg_timeline: list[dict] = []
    clip_i = 1 if intro_added else 0
    for s in segs:
        c = clips[clip_i]
        ap = abs_path(pid, s.get("audio_path"))
        if ap and ap.exists():
            placements.append((c["start"] + PAD_HEAD, ap))
        seg_timeline.append({
            "id": s["id"], "text": s["text"], "start": round(c["start"] + PAD_HEAD, 2),
            "clip_start": c["start"], "duration": round(s["duration"], 2),
            "asset_id": s.get("asset_id"), "asset_start": s.get("asset_start", 0.0),
            "audio_duration": s.get("audio_duration", 0.0),
        })
        clip_i += 1

    # 7) 配音总轨
    progress.update(0.60, "混音", "拼接配音音轨")
    voice_wav = work / "voice_full.wav"
    _mix_voice_track(placements, total_dur, voice_wav)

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

    # 9) ASS 字幕/标题/水印
    progress.update(0.76, "字幕排版", "生成字幕与标题")
    events: list[dict] = []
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
            if not ttl:
                ttl = re.split(r"[，。！？；,.!?;]", (seg or {}).get("text", ""))[0][:14]
            if ttl:
                events.append({
                    "start": st["clip_start"] + 0.35,
                    "end": min(total_dur, st["clip_start"] + 2.9),
                    "style": "Title",
                    "text": ttl,
                })
    if theme.watermark:
        events.append({"start": 0.0, "end": total_dur, "style": "Mono", "text": theme.watermark})
    ass_path = work / "subs.ass"
    ass_path.write_text(build_ass(theme, events), encoding="utf-8")

    # 10) 最终合成
    progress.update(0.80, "合成输出", "合成画面/转场/字幕/音轨")
    out_dir = project_dir(pid) / "output"
    out_dir.mkdir(exist_ok=True)
    ts = int(time.time())
    suffix = f"_v{variant}" if variant is not None else ""
    out_path = out_dir / f"final_{ts}{suffix}.mp4"
    cover_path = out_dir / f"cover_{ts}{suffix}.jpg"
    _final_compose(clips, xfade_events, avatar_mov, avatar_full, theme, voice_wav,
                   ass_path, work, out_path, total_dur, W, H, FPS, quality, pid, rng=rng)
    protect = {out_path}
    if save and variant is None and project.output:
        cur = abs_path(pid, project.output)
        if cur and cur.exists():
            protect.add(cur)
    _prune_outputs(out_dir, keep=6, protect=protect)

    # 11) 写回项目（混剪变体不覆盖项目主成片；锁内重读最新项目，避免覆盖渲染期间的用户编辑）
    if save and variant is None:
        with project_lock(pid):
            fresh = load_project(pid)
            fresh.segments = [ScriptSegment(**s) for s in segs]
            fresh.output = str(out_path.relative_to(project_dir(pid)))
            fresh.output_duration = round(total_dur, 2)
            fresh.version = (fresh.version or 0) + 1
            fresh.settings = {**(fresh.settings or {}), "timeline": seg_timeline}
            save_project(fresh)

    # 12) 封面
    try:
        ss = min(total_dur * 0.35, max(0.2, total_dur - 0.3))
        run([FF, "-hide_banner", "-loglevel", "error", "-y", "-ss", f"{ss:.2f}", "-i", str(out_path),
             "-frames:v", "1", "-vf", "scale=640:-2", str(cover_path)], timeout=120)
    except cancel.Cancelled:
        raise
    except Exception:
        pass

    progress.update(1.0, "完成", f"输出: {out_path.name}")
    return {
        "output": str(out_path),
        "cover": str(cover_path) if cover_path.exists() else None,
        "duration": round(total_dur, 2),
        "resolution": f"{W}x{H}",
        "segments": len(segs),
        "size": out_path.stat().st_size,
        "timeline": seg_timeline,
        "variant": variant,
    }


def render_variants(project: Project, count: int = 3, quality: str = "fast",
                    mode: str = "preview", progress: Progress | None = None) -> dict:
    """批量混剪：同一套文案/配音，随机转场+随机特效+随机 BGM 生成 count 个版本。"""
    progress = progress or Progress()
    # 先准备一次配音与分镜并写回项目，后续各变体复用（不重复 TTS）
    progress.update(0.02, "准备", "准备文案、配音与分镜")
    voice = project.voice or "zh-CN-XiaoxiaoNeural"
    rate = project.voice_rate or "+0%"
    segs = prepare_segments(project, voice, rate, progress, force_tts=False)
    _apply_segment_durations(segs)
    _auto_match_segments(segs, project.assets)  # 素材匹配（与主渲染一致）
    with project_lock(project.id):
        fresh = load_project(project.id)
        fresh.segments = [ScriptSegment(**s) for s in segs]
        save_project(fresh)
        project = fresh

    variants: list[dict] = []
    for v in range(count):
        p = progress
        p.update(0.15 + 0.8 * v / max(1, count), "混剪", f"生成第 {v + 1}/{count} 版")
        try:
            def cb(info: dict, base=v):
                p.update(0.15 + 0.8 * (base + info.get("progress", 0)) / max(1, count),
                         info.get("stage", ""), f"第 {base + 1}/{count} 版 · {info.get('detail', '')}")
            r = render_project(project, Progress(cb), quality=quality, mode=mode,
                               variant=v, save=False)
            variants.append({"index": v, "output": r["output"], "duration": r["duration"],
                             "size": r["size"], "resolution": r["resolution"]})
        except cancel.Cancelled:
            # 用户取消：不再继续后面的版本，直接向上抛给任务调度器
            raise
        except Exception as e:
            variants.append({"index": v, "error": str(e)[:300]})
    p.update(1.0, "完成", f"已生成 {len([x for x in variants if x.get('output')])} 个版本")
    return {"variants": variants}


def _final_compose(clips: list[dict], xfade_events: list[tuple[int, float, float]],
                   avatar_mov: Path | None, avatar_full: bool, theme: ThemeConfig,
                   voice_wav: Path, ass_path: Path, work: Path, out_path: Path,
                   total_dur: float, W: int, H: int, FPS: int, quality: str,
                   pid: str, rng: random.Random | None = None) -> None:
    """最终合成：xfade 转场 + 数字人叠加 + 进度条 + ASS 字幕 + 音轨。"""
    rng = rng or random.Random()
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
    # 主题里可写项目内路径（bgm/xxx.mp3）、内置曲目名（output001.mp3 / random）或 "none"（显式关闭）
    if theme.bgm and not bgm_disabled:
        if theme.bgm in ("random", "auto") or theme.bgm.startswith("output"):
            bgm_path = bgm_lib.resolve_track(theme.bgm, rng=rng)
        else:
            bgm_path = abs_path(pid, theme.bgm)
    # 设置里开启“自动配乐”且未显式关闭 BGM 时，自动从内置曲库选一首
    if not bgm_disabled and not (bgm_path and bgm_path.exists()):
        st = settings.get("bgm", {})
        if st.get("auto"):
            bgm_path = bgm_lib.resolve_track(st.get("track") or None, rng=rng)
            if bgm_path:
                theme.bgm_volume = float(st.get("volume", theme.bgm_volume) or theme.bgm_volume)
    if bgm_path and bgm_path.exists():
        inputs += ["-stream_loop", "-1", "-i", str(bgm_path)]
        bgm_i = idx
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
                  f"setsar=1,fps={FPS},format=yuv420p,setpts=PTS-STARTPTS[v{k}]")
    # xfade 链
    cur = "v0"
    xmap = {i: (off, td) for i, off, td in xfade_events}
    for k in range(1, len(clips)):
        if k in xmap:
            off, td = xmap[k]
            trans = clips[k].get("transition") or "fade"
            if trans in ("random", "auto") or trans not in XFADE_TRANSITIONS:
                trans = rng.choice(RANDOM_TRANSITIONS) if trans in ("random", "auto") else "fade"
            outl = f"x{k}"
            fc.append(f"[{cur}][v{k}]xfade=transition={trans}:duration={td:.3f}:offset={off:.3f}[{outl}]")
            cur = outl
        else:
            outl = f"j{k}"
            fc.append(f"[{cur}][v{k}]concat=n=2:v=1:a=0[{outl}]")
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
    # 片头淡入 + 片尾淡出（支持各自独立开关）
    fade_in = min(float(theme.fade_in or 0), 1.2)
    fade_out = min(float(theme.fade_out or 0), 1.5)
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

    # 音频
    if bgm_i is not None:
        fc.append(f"[{bgm_i}:a]volume={float(theme.bgm_volume):.3f},"
                  f"afade=t=in:st=0:d=1.0,afade=t=out:st={max(0.0, total_dur - 1.2):.2f}:d=1.2[bgm]")
        fc.append(f"[{voice_i}:a]volume={float(theme.voice_volume):.3f},apad=whole_dur={total_dur:.3f}[vo]")
        fc.append(f"[vo][bgm]amix=inputs=2:duration=longest:dropout_transition=0:normalize=0,"
                  f"atrim=0:{total_dur:.3f}[aout]")
    else:
        fc.append(f"[{voice_i}:a]volume={float(theme.voice_volume):.3f},"
                  f"apad=whole_dur={total_dur:.3f},atrim=0:{total_dur:.3f}[aout]")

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
