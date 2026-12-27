"""图形与字幕排版：片头片尾卡、占位画面、颜色换算、ASS 字幕生成。"""
from __future__ import annotations

from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw, ImageFont

from .config import find_cjk_font
from .models import ThemeConfig

FONT_PATH = find_cjk_font() or ""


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


def _ass_color(hex_color: str, alpha: int | None = None) -> str:
    """ASS 颜色 &HAABBGGRR（alpha 0 不透明，255 全透明）。支持 #RRGGBBAA 自动换算透明度。"""
    h = (hex_color or "#000000").strip().lstrip("#")
    if alpha is None:
        if len(h) == 8:
            try:
                css_opacity = int(h[6:8], 16)
                alpha = max(0, min(255, 255 - css_opacity))
            except Exception:
                alpha = 0
        else:
            alpha = 0
    r, g, b = _hex_to_rgb(hex_color)
    return f"&H{alpha:02X}{b:02X}{g:02X}{r:02X}"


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
    """events: [{start, end, style, text}]；style 为 Default/Title/Mono/Big。

    采用短视频实拍风格（BorderStyle=1 清晰描边 + 柔和阴影，告别 PPT 大黑块）。
    """
    W, H = theme.width, theme.height
    base = min(W, H)
    sub_size = int(theme.sub_size * (base / 720))
    title_size = int(theme.title_size * (base / 720))
    sub_align = {"bottom": 2, "middle": 5, "top": 8}.get(theme.sub_position, 2)
    m_v = int(base * 0.06)
    sub_outline = max(2.0, round(sub_size * 0.065, 1))
    sub_shadow = max(1.0, round(sub_size * 0.035, 1))
    title_outline = max(2.0, round(title_size * 0.06, 1))
    styles = [
        # Default: 实拍风白字 + 精致深色描边 + 柔和投影（BorderStyle=1，无生硬黑盒）
        f"Style: Default,{_fontname()},{sub_size},{_ass_color(theme.sub_color)},&H000000FF,"
        f"{_ass_color(theme.sub_bg)},&H78000000,-1,0,0,0,100,100,1,0,1,"
        f"{sub_outline},{sub_shadow},{sub_align},{m_v},{m_v},{int(base * 0.08)},1",
        # Title: 简洁电影感叠字标题（仅显式提供时出现，无 PPT 色块条）
        f"Style: Title,{_fontname()},{title_size},{_ass_color(theme.text_color)},&H000000FF,"
        f"&H28000000,&H80000000,-1,0,0,0,100,100,2,0,1,"
        f"{title_outline},2,8,{int(base * 0.06)},{int(base * 0.06)},{int(base * 0.10)},1",
        # Mono: 轻盈半透明水印/角标
        f"Style: Mono,{_fontname()},{int(base * 0.024)},{_ass_color('#FFFFFF', 140)},&H000000FF,"
        f"&H50000000,&H00000000,0,0,0,0,100,100,1,0,1,1,0,9,{int(base * 0.04)},{int(base * 0.04)},"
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
        txt = _escape_ass(e["text"])
        if st == "Title":
            txt = r"{\fad(240,260)}" + txt
        elif st == "Default":
            txt = r"{\fad(60,60)}" + txt
        ev_lines.append(
            f"Dialogue: 0,{_ass_time(e['start'])},{_ass_time(e['end'])},{st},,0,0,0,,"
            f"{txt}"
        )
    return head + "\n".join(ev_lines) + "\n"
