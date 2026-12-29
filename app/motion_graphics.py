"""代码动效引擎（Motion Graphics）：直接用代码逐帧渲染丝滑信息图、数据卡、步骤流程图与高亮金句。

审美规范（吸收《AI短视频全套工作流》动效 Skill 原则）：
1. 严禁静态 PPT / 大字报：所有核心元素采用错峰三次缓出（Cubic Ease-Out）进场与持续微动效
2. 严守安全边距（上下左右 ≥ 9% 留白），底部为字幕区预留清晰空间
3. 实时直出 FFmpeg rawvideo 管道，零中间图片落盘，适配 16:9 横屏与 9:16 竖屏
"""
from __future__ import annotations

import math
import re
import subprocess
from pathlib import Path

from PIL import Image, ImageDraw

from . import cancel
from .config import ffmpeg_exe
from .graphics import _font, _hex_to_rgb, _wrap_cjk
from .models import ThemeConfig

FF = ffmpeg_exe()

MG_TEMPLATES: dict[str, dict] = {
    "mg:metric": {
        "id": "mg:metric",
        "name": "📊 代码动效 · 数据指标卡",
        "desc": "自动提取文案核心数字，动态递增计数 + 发光进度条",
    },
    "mg:steps": {
        "id": "mg:steps",
        "name": "🔀 代码动效 · 步骤流程图",
        "desc": "多节点连线渐进点亮 + 流程流光，适合原理与操作拆解",
    },
    "mg:compare": {
        "id": "mg:compare",
        "name": "⚖️ 代码动效 · 双栏对比卡",
        "desc": "传统方案 vs 升级方案双卡错峰弹入，核心优势一目了然",
    },
    "mg:quote": {
        "id": "mg:quote",
        "name": "✨ 代码动效 · 高亮金句卡",
        "desc": "高能观点色块扫光 + 逐行滑入 + 底部律动波形",
    },
}


def is_mg_asset(asset_id: str | None) -> bool:
    return bool(asset_id and str(asset_id).strip().lower().startswith("mg:"))


def list_mg_templates() -> list[dict]:
    return list(MG_TEMPLATES.values())


def _ease_out_cubic(x: float) -> float:
    u = max(0.0, min(1.0, x))
    return 1.0 - (1.0 - u) ** 3


def _ease_out_back(x: float) -> float:
    u = max(0.0, min(1.0, x))
    c1 = 1.35
    c3 = c1 + 1.0
    return 1.0 + c3 * ((u - 1.0) ** 3) + c1 * ((u - 1.0) ** 2)


def _extract_metric(text: str, title: str) -> tuple[float | None, str, str]:
    """从文案或标题中提取核心数字与单位（如 95%、120㎡、3.5倍、10秒）。"""
    combined = f"{title} {text}"
    m = re.search(r"(\d+(?:\.\d+)?)\s*(%|％|倍|万|亿|㎡|平|米|秒|分钟|小时|天|年|个|款|元|k|K|\+)?", combined)
    if m:
        val = float(m.group(1))
        unit = (m.group(2) or "").replace("％", "%")
        label = (title or re.sub(r"[，。！？!?]+$", "", text.strip()))[:18]
        return val, unit, label
    return None, "", (title or text.strip())[:18]


def _extract_steps(text: str, title: str) -> list[str]:
    """把文案拆成 2~4 个紧凑流程节点短语。"""
    cleaned = re.sub(r"[。！？!?]+", "，", text.strip())
    parts = [p.strip("，、；,;：: ") for p in re.split(r"[，、；,;→\->/]+", cleaned) if len(p.strip()) >= 2]
    if len(parts) < 2:
        words = text.strip()
        mid = max(2, len(words) // 2)
        parts = [words[:mid], words[mid:]] if len(words) >= 4 else [title or "步骤一", words or "步骤二"]
    return [p[:14] for p in parts[:4]]


def _extract_compare(text: str, title: str) -> tuple[str, str]:
    """提取左右对比文案。"""
    for sep in ("而不是", "相比", "对比", "VS", "vs", "，而", "，但", "但是"):
        if sep in text:
            a, b = text.split(sep, 1)
            a, b = a.strip("，。！？ "), b.strip("，。！？ ")
            if a and b:
                return a[:24], b[:24]
    parts = _extract_steps(text, title)
    if len(parts) >= 2:
        return parts[0][:24], parts[1][:24]
    return "传统繁琐方式", (title or text.strip() or "AI 自动化工作流")[:24]


def _make_bg_canvas(W: int, H: int, theme: ThemeConfig) -> Image.Image:
    """预渲染暗雅高级演播室底图（微网格 + 柔和径向光晕），每帧浅拷贝复用。"""
    bg1 = _hex_to_rgb(getattr(theme, "bg", None) or "#0B1020")
    acc = _hex_to_rgb(getattr(theme, "accent", None) or "#4F8CFF")
    # 保证动效底图偏深沉高级，突出卡片层次
    base_rgb = (min(36, bg1[0]), min(42, bg1[1]), min(62, bg1[2]))
    img = Image.new("RGB", (W, H), base_rgb)
    d = ImageDraw.Draw(img, "RGBA")

    # 细腻工程网格线（极低透明度，营造代码动效精致感）
    step = max(36, min(W, H) // 14)
    grid_col = (255, 255, 255, 11)
    for x in range(0, W, step):
        d.line([(x, 0), (x, H)], fill=grid_col, width=1)
    for y in range(0, H, step):
        d.line([(0, y), (W, y)], fill=grid_col, width=1)

    # 顶部与右下角极柔和主题色光斑
    for cx, cy, rad, alpha in (
        (int(W * 0.22), int(H * 0.18), int(min(W, H) * 0.42), 28),
        (int(W * 0.80), int(H * 0.72), int(min(W, H) * 0.45), 24),
    ):
        for r_i in range(4, 0, -1):
            rr = int(rad * r_i / 4)
            d.ellipse([cx - rr, cy - rr, cx + rr, cy + rr], fill=(*acc, int(alpha / r_i)))
    return img


def render_mg_clip(
    mg_type: str,
    text: str,
    title: str,
    theme: ThemeConfig,
    dst: Path,
    dur: float,
    W: int,
    H: int,
    FPS: int,
) -> None:
    """按指定代码动效模板渲染完整 MP4 分镜片段（实时管道喂给 FFmpeg，零磁盘缓存图片）。"""
    kind = (mg_type or "mg:quote").strip().lower()
    if kind not in MG_TEMPLATES:
        kind = "mg:quote"
    dur = max(0.6, float(dur))
    W, H, FPS = int(W), int(H), max(12, int(FPS))
    n_frames = max(1, int(math.ceil(dur * FPS)))

    acc = _hex_to_rgb(theme.accent or "#4F8CFF")
    bg_base = _make_bg_canvas(W, H, theme)
    vertical = H > W
    pad_x = int(W * 0.09)
    pad_y = int(H * 0.10)
    usable_w = W - pad_x * 2
    usable_h = int(H * 0.76) - pad_y  # 底部预留 24% 给字幕安全区

    # 预加载字号（避免每帧重复加载字体文件）
    f_badge = _font(max(16, int(min(W, H) * 0.024)))
    f_title = _font(max(24, int(min(W, H) * (0.044 if vertical else 0.048))))
    f_body = _font(max(20, int(min(W, H) * (0.034 if vertical else 0.036))))
    f_big = _font(max(54, int(min(W, H) * (0.125 if vertical else 0.145))))
    f_small = _font(max(16, int(min(W, H) * 0.025)))

    # 预解析内容
    metric_val, metric_unit, metric_label = _extract_metric(text, title)
    steps_list = _extract_steps(text, title)
    cmp_left, cmp_right = _extract_compare(text, title)
    quote_lines = _wrap_cjk(text.strip() or title or "核心观点呈现", 13 if vertical else 18)[:4]

    cmd = [
        FF, "-hide_banner", "-loglevel", "error", "-y",
        "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{W}x{H}", "-r", str(FPS),
        "-i", "-", "-t", f"{dur:.3f}", "-an",
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "19", "-pix_fmt", "yuv420p",
        str(dst),
    ]
    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stderr=subprocess.PIPE)
    cancelled = False
    try:
        for fi in range(n_frames):
            if fi % 15 == 0:
                cancel.check()
            t = fi / float(FPS)
            p_in = _ease_out_cubic(min(1.0, t / 0.55))
            # 结尾 0.22s 轻柔收束
            fade_tail = 1.0 if (dur - t) > 0.22 else max(0.0, (dur - t) / 0.22)

            frame = bg_base.copy()
            d = ImageDraw.Draw(frame, "RGBA")

            # 左上角微光角标
            badge_y = pad_y + int((1.0 - p_in) * 16)
            badge_text = {
                "mg:metric": "KEY METRIC · 核心数据",
                "mg:steps": "WORKFLOW · 核心流程",
                "mg:compare": "COMPARISON · 方案对比",
                "mg:quote": "HIGHLIGHT · 核心洞察",
            }[kind]
            d.rounded_rectangle(
                [pad_x, badge_y, pad_x + min(usable_w, int(min(W, H) * 0.44)), badge_y + max(32, int(min(W, H) * 0.048))],
                radius=14,
                fill=(*acc, int(44 * p_in)),
                outline=(*acc, int(170 * p_in)),
                width=2,
            )
            d.text((pad_x + 16, badge_y + 7), badge_text, font=f_badge, fill=(235, 244, 255, int(245 * p_in)))

            card_top = badge_y + max(52, int(min(W, H) * 0.08))
            card_bot = min(H - int(H * 0.20), card_top + usable_h)
            card_h = max(180, card_bot - card_top)

            if kind == "mg:metric":
                # 主数据玻璃态卡片
                slide_y = int((1.0 - p_in) * 34)
                c_y0, c_y1 = card_top + slide_y, card_bot + slide_y
                d.rounded_rectangle(
                    [pad_x, c_y0, W - pad_x, c_y1],
                    radius=26,
                    fill=(18, 25, 42, int(225 * fade_tail)),
                    outline=(*acc, int(150 * p_in)),
                    width=2,
                )
                # 数字平滑滚动计数动画
                count_p = _ease_out_cubic(min(1.0, max(0.0, (t - 0.12) / min(1.1, dur * 0.55))))
                if metric_val is not None:
                    cur_v = metric_val * count_p
                    num_str = f"{cur_v:.1f}" if (metric_val % 1 != 0) else f"{int(round(cur_v))}"
                    big_txt = f"{num_str}{metric_unit}"
                else:
                    big_txt = (title or "100%")[:8]
                d.text((pad_x + 36, c_y0 + int(card_h * 0.14)), big_txt, font=f_big, fill=(*acc, 255))
                d.text((pad_x + 36, c_y0 + int(card_h * 0.56)), metric_label, font=f_title, fill=(242, 246, 255, int(245 * p_in)))
                # 动态发光进度条
                bar_x0, bar_x1 = pad_x + 36, W - pad_x - 36
                bar_y = c_y0 + int(card_h * 0.78)
                bar_h = max(12, int(min(W, H) * 0.020))
                d.rounded_rectangle([bar_x0, bar_y, bar_x1, bar_y + bar_h], radius=bar_h // 2, fill=(255, 255, 255, 26))
                fill_ratio = min(0.96, 0.25 + 0.65 * count_p + 0.03 * math.sin(t * 4.0))
                fx1 = bar_x0 + max(bar_h, int((bar_x1 - bar_x0) * fill_ratio))
                d.rounded_rectangle([bar_x0, bar_y, fx1, bar_y + bar_h], radius=bar_h // 2, fill=(*acc, 240))

            elif kind == "mg:steps":
                # 多节点错峰入场流程图（竖屏纵向排列，横屏横向/双排）
                n_st = len(steps_list)
                gap = max(14, int(min(W, H) * 0.025))
                if vertical or n_st >= 4:
                    row_h = max(62, (card_h - gap * (n_st - 1)) // n_st)
                    for idx_s, st_txt in enumerate(steps_list):
                        sp = _ease_out_cubic(min(1.0, max(0.0, (t - idx_s * 0.20) / 0.42)))
                        ry0 = card_top + idx_s * (row_h + gap) + int((1.0 - sp) * 26)
                        ry1 = ry0 + row_h
                        active_glow = 1.0 if (t >= idx_s * (dur / max(1, n_st))) else 0.35
                        d.rounded_rectangle(
                            [pad_x, ry0, W - pad_x, ry1],
                            radius=18,
                            fill=(20, 28, 48, int(230 * sp)),
                            outline=(*acc, int(190 * sp * active_glow)),
                            width=2,
                        )
                        # 序号圆徽章
                        rad = max(18, min(26, row_h // 3))
                        cx, cy = pad_x + 34, (ry0 + ry1) // 2
                        d.ellipse([cx - rad, cy - rad, cx + rad, cy + rad], fill=(*acc, int(235 * sp)))
                        d.text((cx - 7, cy - 12), str(idx_s + 1), font=f_badge, fill=(10, 14, 24, int(255 * sp)))
                        d.text((pad_x + 76, cy - 16), st_txt, font=f_body, fill=(240, 245, 255, int(245 * sp)))
                        if idx_s < n_st - 1:
                            d.line([(cx, ry1 + 2), (cx, ry1 + gap - 2)], fill=(*acc, int(160 * sp)), width=3)
                else:
                    col_w = (usable_w - gap * (n_st - 1)) // n_st
                    for idx_s, st_txt in enumerate(steps_list):
                        sp = _ease_out_back(min(1.0, max(0.0, (t - idx_s * 0.22) / 0.48)))
                        cx0 = pad_x + idx_s * (col_w + gap)
                        cy0 = card_top + int((1.0 - min(1.0, sp)) * 32)
                        cy1 = cy0 + min(card_h, int(H * 0.44))
                        d.rounded_rectangle(
                            [cx0, cy0, cx0 + col_w, cy1],
                            radius=22,
                            fill=(20, 28, 48, int(232 * min(1.0, sp))),
                            outline=(*acc, int(185 * min(1.0, sp))),
                            width=2,
                        )
                        d.text((cx0 + 24, cy0 + 22), f"0{idx_s + 1}", font=f_title, fill=(*acc, 245))
                        wrapped = _wrap_cjk(st_txt, 8)[:3]
                        for wi, wl in enumerate(wrapped):
                            d.text((cx0 + 24, cy0 + 84 + wi * 38), wl, font=f_body, fill=(242, 246, 255, 245))

            elif kind == "mg:compare":
                # 双栏对比卡片（左：暗红/灰传统方式，右：主题高亮新方案）
                gap = max(18, int(min(W, H) * 0.032))
                p_left = _ease_out_cubic(min(1.0, t / 0.45))
                p_right = _ease_out_cubic(min(1.0, max(0.0, (t - 0.28) / 0.50)))
                if vertical:
                    half_h = (card_h - gap) // 2
                    boxes = [
                        (pad_x, card_top + int((1 - p_left) * 24), W - pad_x, card_top + half_h, (180, 75, 85), "BEFORE · 痛点 / 对比", cmp_left, p_left),
                        (pad_x, card_top + half_h + gap + int((1 - p_right) * 24), W - pad_x, card_bot, acc, "AFTER · 升级方案 ✓", cmp_right, p_right),
                    ]
                else:
                    half_w = (usable_w - gap) // 2
                    boxes = [
                        (pad_x, card_top + int((1 - p_left) * 28), pad_x + half_w, card_bot, (180, 75, 85), "BEFORE · 痛点 / 对比", cmp_left, p_left),
                        (pad_x + half_w + gap, card_top + int((1 - p_right) * 28), W - pad_x, card_bot, acc, "AFTER · 升级方案 ✓", cmp_right, p_right),
                    ]
                for x0, y0, x1, y1, col, hdr, txt_b, pr in boxes:
                    d.rounded_rectangle(
                        [x0, y0, x1, y1], radius=24,
                        fill=(20, 27, 44, int(232 * pr)),
                        outline=(*col, int(190 * pr)), width=2,
                    )
                    d.text((x0 + 26, y0 + 24), hdr, font=f_badge, fill=(*col, int(245 * pr)))
                    for li, line in enumerate(_wrap_cjk(txt_b, 10 if not vertical else 14)[:3]):
                        d.text((x0 + 26, y0 + 74 + li * 42), line, font=f_body, fill=(242, 246, 255, int(248 * pr)))

            else:
                # mg:quote 高亮金句卡（色块扫光 + 逐行滑入 + 底部律动声波）
                accent_bar_h = int(card_h * 0.65 * p_in)
                d.rounded_rectangle(
                    [pad_x, card_top + 12, pad_x + 10, card_top + 12 + max(12, accent_bar_h)],
                    radius=5, fill=(*acc, 245),
                )
                line_step = max(46, int(min(W, H) * 0.072))
                for li, ql in enumerate(quote_lines):
                    lp = _ease_out_cubic(min(1.0, max(0.0, (t - li * 0.16) / 0.45)))
                    lx = pad_x + 34 + int((1.0 - lp) * 28)
                    ly = card_top + 18 + li * line_step
                    d.text((lx, ly), ql, font=f_title, fill=(246, 249, 255, int(252 * lp)))
                # 底部动态声波柱
                wave_y = card_bot - 18
                for bi in range(18):
                    bh = int(8 + 20 * abs(math.sin(t * 5.2 + bi * 0.45)))
                    bx = pad_x + 34 + bi * 18
                    if bx < W - pad_x:
                        d.rounded_rectangle([bx, wave_y - bh, bx + 8, wave_y], radius=4, fill=(*acc, 185))

            if title and kind != "mg:metric":
                d.text((pad_x, card_bot + 16), title[:24], font=f_small, fill=(185, 200, 224, int(190 * p_in)))

            proc.stdin.write(frame.tobytes())
    except cancel.Cancelled:
        cancelled = True
        proc.kill()
        raise
    finally:
        try:
            proc.stdin.close()
        except Exception:
            pass
        err = proc.stderr.read().decode("utf-8", errors="replace")
        rc = proc.wait()
    if not cancelled and (rc != 0 or not dst.exists() or dst.stat().st_size == 0):
        raise RuntimeError(f"代码动效镜头渲染失败: {err[-400:]}")
