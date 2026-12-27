"""本地数字人引擎：用 Pillow 生成口播主播，口型由配音音频包络驱动。

特性：
- 3 种风格：professional / casual / tech
- 口型开合与说话状态由音频振幅驱动
- 眨眼、轻微点头/晃动、表情变化、说话声波环
- 输出 RGBA 图像，支持小窗/全屏
"""
from __future__ import annotations

import math
from PIL import Image, ImageDraw, ImageFilter

STYLES: dict[str, dict] = {
    "professional": {
        "bg": (22, 40, 76), "bg2": (34, 64, 120), "suit": (36, 66, 130), "suit_dark": (26, 48, 96),
        "skin": (247, 203, 174), "skin_dark": (226, 172, 140),
        "hair": (42, 32, 30), "hair_hi": (84, 64, 56),
        "accent": (94, 160, 255), "shirt": (240, 244, 250), "tie": (210, 70, 70),
        "blush": (250, 170, 160), "long_hair": True,
    },
    "casual": {
        "bg": (70, 44, 28), "bg2": (120, 74, 44), "suit": (214, 122, 58), "suit_dark": (176, 92, 40),
        "skin": (250, 212, 184), "skin_dark": (230, 182, 150),
        "hair": (58, 38, 26), "hair_hi": (110, 76, 52),
        "accent": (255, 190, 90), "shirt": (255, 247, 236), "tie": None,
        "blush": (250, 176, 160), "long_hair": False,
    },
    "tech": {
        "bg": (12, 26, 50), "bg2": (18, 48, 90), "suit": (22, 96, 150), "suit_dark": (16, 66, 108),
        "skin": (244, 206, 180), "skin_dark": (222, 176, 148),
        "hair": (28, 36, 48), "hair_hi": (62, 84, 110),
        "accent": (64, 224, 255), "shirt": (230, 248, 255), "tie": None,
        "blush": (245, 170, 165), "long_hair": False,
    },
}


class AvatarRenderer:
    """渲染数字人单帧（RGBA）。逻辑坐标系 480x480，按 size 缩放。"""

    def __init__(self, style: str = "professional", size: int = 480):
        self.style = STYLES.get(style, STYLES["professional"])
        self.out_size = int(size)
        self.base = 480
        self._bg_base = self._build_bg_base()
        self._ring_base = self._build_ring_base()
        self._mask_cache: dict[int, Image.Image] = {}

    def _build_bg_base(self) -> Image.Image:
        """预渲染静态径向柔光底图（每帧复用，避免每帧重复高开销的高斯模糊）。"""
        s = self.style
        W = H = self.base
        img = Image.new("RGBA", (W, H), (*s["bg"], 255))
        glow = Image.new("RGBA", (W, H), (0, 0, 0, 0))
        gd = ImageDraw.Draw(glow)
        glow_r = int(W * 0.62)
        cx, cy = W // 2, int(H * 0.38)
        gd.ellipse([cx - glow_r, cy - glow_r, cx + glow_r, cy + glow_r],
                   fill=(*s["bg2"], 180))
        glow = glow.filter(ImageFilter.GaussianBlur(W * 0.10))
        img.alpha_composite(glow)
        return img

    def _build_ring_base(self) -> Image.Image:
        """预渲染满透明度的模糊光环，每帧按音量缩放 alpha 叠加。"""
        s = self.style
        W = H = self.base
        ring = Image.new("RGBA", (W, H), (0, 0, 0, 0))
        rd = ImageDraw.Draw(ring)
        cx, cy = W // 2, int(H * 0.38)
        rr = int(W * 0.34)
        rd.ellipse([cx - rr, cy - rr, cx + rr, cy + rr],
                   outline=(*s["accent"], 255), width=6)
        return ring.filter(ImageFilter.GaussianBlur(6))

    def _make_bg(self, accent_glow: float) -> Image.Image:
        """带径向柔光与呼吸光环的卡片背景。"""
        img = self._bg_base.copy()
        scale = (40 + 110 * max(0.0, min(1.0, accent_glow))) / 255.0
        ring = self._ring_base.copy()
        r, g, b, a = ring.split()
        a = a.point(lambda v: int(v * scale))
        ring.putalpha(a)
        img.alpha_composite(ring)
        return img

    def _draw_person(self, img: Image.Image, t: float, envelope: float, speaking: bool,
                     nod: float, lip_spread: float = 0.0):
        s = self.style
        d = ImageDraw.Draw(img, "RGBA")
        W = H = self.base

        # 呼吸 + 点头 + 轻微摆动
        bob = math.sin(t * 2.2) * 2.5 + nod * 8.0
        sway = math.sin(t * 1.3 + 0.5) * 2.0
        cx = W // 2 + sway
        body_top = 306 + bob * 0.5

        head_cy = 182 + bob
        head_rx, head_ry = 104, 114

        # ---- 后层头发 ----
        hair = (*s["hair"], 255)
        if s["long_hair"]:
            # 两侧长发垂到肩部
            for sx in (-1, 1):
                d.rounded_rectangle([cx + sx * 96 - 34, head_cy - 70, cx + sx * 96 + 34,
                                     head_cy + 150], radius=34, fill=hair)
        # 后脑头发（覆盖头顶与两侧，止于下颌上方）
        d.ellipse([cx - head_rx - 16, head_cy - head_ry - 12, cx + head_rx + 16, head_cy + 86],
                  fill=hair)

        # ---- 肩膀/上衣 ----
        shoulder_w = 196
        d.rounded_rectangle([cx - shoulder_w, body_top, cx + shoulder_w, H + 80],
                            radius=66, fill=(*s["suit_dark"], 255))
        d.rounded_rectangle([cx - shoulder_w + 7, body_top - 6, cx + shoulder_w - 7, H + 80],
                            radius=60, fill=(*s["suit"], 255))
        # 脖子
        d.rounded_rectangle([cx - 28, head_cy + 62, cx + 28, body_top + 26], radius=18,
                            fill=(*s["skin_dark"], 255))
        # 衬衫领口
        d.polygon([(cx - 44, body_top + 2), (cx + 44, body_top + 2), (cx + 20, body_top + 88),
                   (cx - 20, body_top + 88)], fill=(*s["shirt"], 255))
        # 西装翻领
        d.polygon([(cx - 82, body_top + 2), (cx - 30, body_top + 86), (cx - 56, body_top + 148)],
                  fill=(*s["suit_dark"], 255))
        d.polygon([(cx + 82, body_top + 2), (cx + 30, body_top + 86), (cx + 56, body_top + 148)],
                  fill=(*s["suit_dark"], 255))
        # 领带
        if s.get("tie"):
            d.polygon([(cx - 12, body_top + 36), (cx + 12, body_top + 36), (cx + 18, body_top + 64),
                       (cx, body_top + 150), (cx - 18, body_top + 64)], fill=(*s["tie"], 255))
        # tech 风格：麦克风
        if self.style is STYLES["tech"]:
            d.rounded_rectangle([cx + 44, body_top + 34, cx + 62, body_top + 82], radius=8,
                                fill=(*s["accent"], 255))

        # ---- 耳朵 ----
        d.ellipse([cx - head_rx - 12, head_cy - 8, cx - head_rx + 16, head_cy + 38],
                  fill=(*s["skin_dark"], 255))
        d.ellipse([cx + head_rx - 16, head_cy - 8, cx + head_rx + 12, head_cy + 38],
                  fill=(*s["skin_dark"], 255))

        # ---- 脸 ----
        d.ellipse([cx - head_rx, head_cy - head_ry, cx + head_rx, head_cy + head_ry],
                  fill=(*s["skin"], 255))
        # 腮红（直接画在不透明底上，RGBA 混合）
        d.ellipse([cx - 86, head_cy + 22, cx - 50, head_cy + 50], fill=(*s["blush"], 110))
        d.ellipse([cx + 50, head_cy + 22, cx + 86, head_cy + 50], fill=(*s["blush"], 110))

        # ---- 前层头发：整洁刘海 ----
        # 顶部发盖（圆弧 chord）
        d.chord([cx - head_rx - 8, head_cy - head_ry - 16, cx + head_rx + 8, head_cy + 30],
                start=180, end=360, fill=hair)
        # 两侧鬓角
        d.polygon([(cx - head_rx - 8, head_cy - 40), (cx - head_rx + 22, head_cy - 30),
                   (cx - head_rx + 12, head_cy + 32), (cx - head_rx - 6, head_cy + 10)], fill=hair)
        d.polygon([(cx + head_rx + 8, head_cy - 40), (cx + head_rx - 22, head_cy - 30),
                   (cx + head_rx - 12, head_cy + 32), (cx + head_rx + 6, head_cy + 10)], fill=hair)
        # 侧分刘海（一撇弧线发束）
        d.chord([cx - head_rx - 6, head_cy - head_ry - 14, cx + head_rx * 0.55, head_cy + 10],
                start=190, end=350, fill=hair)
        # 发丝高光
        d.arc([cx - 86, head_cy - head_ry - 2, cx + 40, head_cy - 24], start=205, end=320,
              fill=(*s["hair_hi"], 255), width=6)

        # ---- 耳机（tech 风格） ----
        if self.style is STYLES["tech"]:
            d.arc([cx - 122, head_cy - 138, cx + 122, head_cy + 90], start=200, end=340,
                  fill=(*s["accent"], 255), width=10)
            d.rounded_rectangle([cx - 138, head_cy - 16, cx - 108, head_cy + 46], radius=12,
                                fill=(*s["accent"], 255))
            d.rounded_rectangle([cx + 108, head_cy - 16, cx + 138, head_cy + 46], radius=12,
                                fill=(*s["accent"], 255))

        # ---- 眼睛（眨眼） ----
        blink_cycle = 4.2
        blink_phase = t % blink_cycle
        blink = 0.0
        if blink_phase > blink_cycle - 0.16:
            blink = math.sin((blink_cycle - blink_phase) / 0.16 * math.pi)
        eye_open = max(0.10, 1.0 - blink)

        eye_y = head_cy - 6
        for sx in (-1, 1):
            ex = cx + sx * 40
            ew, eh = 23, 20 * eye_open
            # 眼白（深色描边提升层次）
            d.ellipse([ex - ew - 2, eye_y - eh - 2, ex + ew + 2, eye_y + eh + 2],
                      fill=(238, 232, 228, 255))
            d.ellipse([ex - ew, eye_y - eh, ex + ew, eye_y + eh], fill=(255, 255, 255, 255))
            # 瞳孔
            pr = 10
            px = ex + 2
            py = eye_y
            d.ellipse([px - pr, py - pr * eye_open, px + pr, py + pr * eye_open],
                      fill=(56, 42, 38, 255))
            # 眼神光
            d.ellipse([px - 5, py - pr * eye_open + 2, px - 1, py - pr * eye_open + 6],
                      fill=(255, 255, 255, 235))
            # 上眼睑线
            d.arc([ex - ew - 1, eye_y - eh - 1, ex + ew + 1, eye_y + eh + 1], start=200, end=340,
                  fill=(58, 42, 38, 255), width=4)
            # 眉毛（说话时上扬）
            brow_y = eye_y - 36 - (4 * envelope if speaking else 0)
            d.line([ex - 24, brow_y + 5, ex + 4, brow_y - 2, ex + 24, brow_y + 2],
                   fill=hair, width=6)

        # ---- 鼻子 ----
        d.line([cx, head_cy + 8, cx - 4, head_cy + 28], fill=(*s["skin_dark"], 255), width=5)
        d.ellipse([cx - 8, head_cy + 26, cx + 4, head_cy + 33], fill=(*s["skin_dark"], 255))

        # ---- 嘴（口型由 envelope + lip_spread 驱动） ----
        mouth_y = head_cy + 58
        amp = max(0.0, min(1.0, envelope))
        spread = max(-1.0, min(1.0, float(lip_spread)))
        lip = (168, 82, 80, 255)
        if not speaking or amp < 0.05:
            # 微笑闭嘴
            d.arc([cx - 26, mouth_y - 18, cx + 26, mouth_y + 12], start=25, end=155,
                  fill=lip, width=6)
        else:
            open_h = max(6, int((8 + amp * 32) * (1.0 - 0.15 * spread)))
            open_w = max(12, int((18 + amp * 14) * (1.0 + 0.24 * spread)))
            # 口腔
            d.ellipse([cx - open_w, mouth_y - open_h // 2, cx + open_w, mouth_y + open_h // 2],
                      fill=(92, 34, 40, 255))
            # 舌头
            if open_h > 14:
                d.ellipse([cx - open_w + 8, mouth_y + 1, cx + open_w - 8, mouth_y + open_h // 2 - 1],
                          fill=(214, 104, 104, 255))
            # 上排牙齿
            if open_h > 10:
                ty = mouth_y - int(open_h * 0.40)
                d.rounded_rectangle([cx - int(open_w * 0.66), ty, cx + int(open_w * 0.66), ty + 6],
                                    radius=3, fill=(252, 252, 252, 255))
            # 唇线
            d.arc([cx - open_w, mouth_y - open_h // 2, cx + open_w, mouth_y + open_h // 2],
                  start=15, end=165, fill=lip, width=5)

        # ---- 声波装饰 ----
        if speaking and amp > 0.08:
            for side in (-1, 1):
                for i in range(3):
                    rr = 30 + i * 16 + int(math.sin(t * 8 + i) * 3)
                    alpha = int((70 + 100 * amp) * (1 - i * 0.26))
                    bx = cx + side * (head_rx + 30 + i * 15)
                    by = head_cy + 6
                    d.arc([bx - rr, by - rr, bx + rr, by + rr],
                          start=(300 if side > 0 else 140), end=(360 if side > 0 else 200),
                          fill=(*s["accent"], alpha), width=5)

    def render_frame(self, t: float, envelope: float, speaking: bool = True,
                     nod: float = 0.0, card_bg: bool = True, rounded: int = 32,
                     lip_spread: float = 0.0) -> Image.Image:
        """渲染一帧。card_bg=True 带圆角卡片背景；False 透明背景。"""
        W = H = self.base
        if card_bg:
            img = self._make_bg(min(1.0, envelope * 0.8))
            self._draw_person(img, t, envelope, speaking, nod, lip_spread=lip_spread)
        else:
            img = Image.new("RGBA", (W, H), (0, 0, 0, 0))
            # 透明背景下用离屏图层绘制人物，半透明细节保留
            person = Image.new("RGBA", (W, H), (0, 0, 0, 0))
            self._draw_person(person, t, envelope, speaking, nod, lip_spread=lip_spread)
            img.alpha_composite(person)
        out = img.resize((self.out_size, self.out_size), Image.LANCZOS)
        if card_bg and rounded > 0:
            mask = self._mask_cache.get(rounded)
            if mask is None:
                mask = Image.new("L", (self.out_size, self.out_size), 0)
                ImageDraw.Draw(mask).rounded_rectangle(
                    [0, 0, self.out_size - 1, self.out_size - 1], radius=rounded, fill=255)
                self._mask_cache[rounded] = mask
            out.putalpha(mask)
        return out

    def render_preview(self, t: float = 0.6, envelope: float = 0.0, speaking: bool = False,
                       card_bg: bool = True) -> Image.Image:
        return self.render_frame(t, envelope, speaking, 0.0, card_bg)


class AvatarStream:
    """把逐帧拼成可直接喂给 ffmpeg 的原始 RGBA 流（pipe），实现实时渲染无落盘。"""

    def __init__(self, style: str = "professional", size: int = 480, card_bg: bool = True,
                 fps: int = 30, envelope: list[float] | None = None,
                 step: float = 0.04, speaking_ranges: list[tuple[float, float]] | None = None,
                 avatar_id: str | None = None, lip_spread: list[float] | None = None):
        self.av = None
        if avatar_id:
            try:
                from .avatar_3d import Photo3DAvatarRenderer
                self.av = Photo3DAvatarRenderer(avatar_id, size=size)
            except Exception:
                self.av = None
        if self.av is None:
            self.av = AvatarRenderer(style, size)
        self.size = int(size)
        self.card_bg = card_bg
        self.fps = fps
        self.envelope = envelope or []
        self.lip_spread = lip_spread or []
        self.step = step
        self.speaking_ranges = speaking_ranges

    def frame_at(self, t: float) -> Image.Image:
        idx = int(t / self.step)
        env = self.envelope[idx] if 0 <= idx < len(self.envelope) else 0.0
        spread = self.lip_spread[idx] if 0 <= idx < len(self.lip_spread) else 0.0
        speaking = True
        if self.speaking_ranges is not None:
            speaking = any(a - 0.1 <= t <= b + 0.15 for a, b in self.speaking_ranges)
        if not speaking:
            env = 0.0
            spread = 0.0
        nod = (0.35 * math.sin(t * 5.1) + 0.15 * math.sin(t * 9.3)) * env
        return self.av.render_frame(t, env, speaking, nod, self.card_bg, lip_spread=spread)

    def iter_raw_frames(self, duration: float, fps: int | None = None):
        from . import cancel

        fps = fps or self.fps
        n = int(math.ceil(duration * fps))
        for i in range(n):
            if i % 15 == 0:
                cancel.check()
            t = i / fps
            img = self.frame_at(t).convert("RGBA")
            yield img.tobytes()
