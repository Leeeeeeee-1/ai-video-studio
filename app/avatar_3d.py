"""真人 3D 数字人引擎：上传单张人像照片 → 自动构建 3D 深度网格 + 头部 3D 视差转动 + 眨眼 + 音频驱动下颌口型。

纯 NumPy + Pillow 向量化实现，零额外重型依赖，开箱即用；同时预留云端高精口型驱动引擎标识（local_3d）。
"""
from __future__ import annotations

import json
import math
import time
import uuid
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw, ImageEnhance, ImageFilter, ImageOps

from .config import DATA_DIR

AVATARS_DIR = DATA_DIR / "avatars"
AVATARS_INDEX = AVATARS_DIR / "index.json"


def _ensure_dir() -> None:
    AVATARS_DIR.mkdir(parents=True, exist_ok=True)


def _load_index() -> list[dict]:
    _ensure_dir()
    if not AVATARS_INDEX.exists():
        return []
    try:
        data = json.loads(AVATARS_INDEX.read_text("utf-8"))
        return data if isinstance(data, list) else []
    except Exception:
        return []


def _save_index(items: list[dict]) -> None:
    _ensure_dir()
    tmp = AVATARS_INDEX.with_suffix(".tmp")
    tmp.write_text(json.dumps(items, ensure_ascii=False, indent=2), "utf-8")
    tmp.replace(AVATARS_INDEX)


def list_avatars() -> list[dict]:
    items = _load_index()
    valid = []
    for it in items:
        aid = it.get("id")
        if aid and (AVATARS_DIR / aid / "source.png").exists():
            valid.append({
                **it,
                "thumb_url": f"/api/avatars/{aid}/thumb",
                "preview_url": f"/api/avatars/{aid}/preview",
            })
    return valid


def get_avatar(aid: str | None) -> dict | None:
    if not aid:
        return None
    for it in list_avatars():
        if it["id"] == aid:
            return it
    return None


def delete_avatar(aid: str) -> bool:
    import shutil
    items = _load_index()
    new_items = [x for x in items if x.get("id") != aid]
    if len(new_items) == len(items):
        return False
    _save_index(new_items)
    d = AVATARS_DIR / aid
    if d.exists():
        shutil.rmtree(d, ignore_errors=True)
    return True


def _detect_portrait_center(img: Image.Image) -> tuple[float, float]:
    """基于肤色与上部人像先验估计人脸中心（归一化 0~1），确保正方形裁切不切头顶/下巴。"""
    small = img.convert("RGB").resize((128, 128), Image.BILINEAR)
    arr = np.asarray(small, dtype=np.float32)
    r, g, b = arr[:, :, 0], arr[:, :, 1], arr[:, :, 2]
    # 通用肤色像素掩码（兼容暖冷光与不同肤色）
    skin = (
        (r > 75) & (g > 35) & (b > 20)
        & (r > g) & (r > b)
        & ((r - np.minimum(g, b)) > 12)
        & (np.abs(r - g) > 8)
    )
    # 上半部分加权（人脸通常位于上 15% ~ 65%）
    ys, xs = np.mgrid[0:128, 0:128].astype(np.float32)
    prior = np.exp(-(((xs / 128.0 - 0.5) / 0.32) ** 2 + ((ys / 128.0 - 0.36) / 0.28) ** 2))
    weight = skin.astype(np.float32) * prior
    total = float(weight.sum())
    if total > 35.0:
        cx = float((xs * weight).sum() / total) / 128.0
        cy = float((ys * weight).sum() / total) / 128.0
        return max(0.32, min(0.68, cx)), max(0.24, min(0.55, cy))
    return 0.5, 0.38


def _smart_square_portrait(img: Image.Image, size: int = 512) -> tuple[Image.Image, dict]:
    """智能居中裁切人像为正方形，并估计眼/嘴/脸部归一化坐标。"""
    img = ImageOps.exif_transpose(img).convert("RGB")
    w, h = img.size
    cx_n, cy_n = _detect_portrait_center(img)
    side = min(w, h)
    # 以检测到的人脸中心偏下一点作为人像构图中心，留出头顶与肩膀空间
    cx_px = cx_n * w
    cy_px = min(h - side * 0.5, max(side * 0.5, cy_n * h + side * 0.08))
    x0 = int(round(max(0, min(w - side, cx_px - side * 0.5))))
    y0 = int(round(max(0, min(h - side, cy_px - side * 0.5))))
    cropped = img.crop((x0, y0, x0 + side, y0 + side)).resize((size, size), Image.LANCZOS)

    # 轻微质感增强（人像通透度 + 柔和对比）
    cropped = ImageEnhance.Contrast(cropped).enhance(1.05)
    cropped = ImageEnhance.Sharpness(cropped).enhance(1.08)

    # 在裁切后的正方形中再次定位脸部中心
    fcx, fcy = _detect_portrait_center(cropped)
    face_meta = {
        "cx": round(fcx, 3),
        "cy": round(fcy, 3),
        "rx": 0.21,
        "ry": 0.26,
        "eye_y": round(max(0.20, fcy - 0.045), 3),
        "mouth_y": round(min(0.76, fcy + 0.135), 3),
    }
    return cropped, face_meta


def _build_3d_depth_map(size: int, face_meta: dict) -> np.ndarray:
    """构建平滑 3D 人像伪深度图（0~1）：鼻梁/面中最高，双颊次之，肩颈过渡，背景退后。"""
    ys, xs = np.mgrid[0:size, 0:size].astype(np.float32) / float(size)
    cx = float(face_meta.get("cx", 0.5))
    cy = float(face_meta.get("cy", 0.40))
    rx = float(face_meta.get("rx", 0.21))
    ry = float(face_meta.get("ry", 0.26))

    # 1) 3D 头部椭球凸起（面中与鼻梁前突）
    head_r2 = ((xs - cx) / (rx * 1.15)) ** 2 + ((ys - cy) / (ry * 1.15)) ** 2
    head_dome = np.clip(1.0 - head_r2, 0.0, 1.0) ** 0.65

    # 2) 鼻梁/口周微隆起（增强 3D 立体转头视差）
    nose_r2 = ((xs - cx) / (rx * 0.42)) ** 2 + ((ys - (cy + 0.04)) / (ry * 0.52)) ** 2
    nose_peak = np.exp(-nose_r2 * 1.5) * 0.22

    # 3) 颈部与双肩（中景深度）
    shoulder_r2 = ((xs - cx) / 0.46) ** 2 + ((ys - min(0.95, cy + 0.48)) / 0.34) ** 2
    shoulders = np.clip(1.0 - shoulder_r2, 0.0, 1.0) ** 0.7 * 0.62

    # 合成深度场（0.08 背景 ~ 1.0 面中）
    depth = np.maximum(head_dome * 0.85 + nose_peak, shoulders)
    depth = np.clip(0.08 + depth * 0.92, 0.0, 1.0).astype(np.float32)
    return depth


def _bilinear_sample(img_arr: np.ndarray, map_x: np.ndarray, map_y: np.ndarray) -> np.ndarray:
    """纯 NumPy 向量化双线性插值重采样（支持 HxWx3 float32）。"""
    h, w, _ = img_arr.shape
    x = np.clip(map_x, 0.0, w - 1.001)
    y = np.clip(map_y, 0.0, h - 1.001)
    x0 = np.floor(x).astype(np.int32)
    y0 = np.floor(y).astype(np.int32)
    x1 = x0 + 1
    y1 = y0 + 1
    wx = (x - x0)[:, :, None]
    wy = (y - y0)[:, :, None]

    top = img_arr[y0, x0] * (1.0 - wx) + img_arr[y0, x1] * wx
    bot = img_arr[y1, x0] * (1.0 - wx) + img_arr[y1, x1] * wx
    return top * (1.0 - wy) + bot * wy


class Photo3DAvatarRenderer:
    """真人 3D 数字人渲染器：3D 深度视差转头 + 自然眨眼 + 音频驱动下颌/口型微动 + 演播室 3D 轮廓光。"""

    def __init__(self, avatar_id: str, size: int = 360):
        self.avatar_id = avatar_id
        self.out_size = int(size)
        ad = AVATARS_DIR / avatar_id
        src_path = ad / "source.png"
        meta_path = ad / "meta.json"
        if not src_path.exists():
            raise FileNotFoundError(f"3D 数字人素材不存在: {avatar_id}")

        self.meta = json.loads(meta_path.read_text("utf-8")) if meta_path.exists() else {}
        self.face_meta = self.meta.get("face") or {
            "cx": 0.5, "cy": 0.40, "rx": 0.21, "ry": 0.26, "eye_y": 0.355, "mouth_y": 0.535,
        }

        with Image.open(src_path) as im:
            rgb = im.convert("RGB").resize((self.out_size, self.out_size), Image.LANCZOS)
        self._src_arr = np.asarray(rgb, dtype=np.float32)

        depth_path = ad / "depth.npy"
        if depth_path.exists():
            d512 = np.load(depth_path)
            d_img = Image.fromarray((np.clip(d512, 0, 1) * 255).astype(np.uint8)).resize(
                (self.out_size, self.out_size), Image.BILINEAR
            )
            self._depth = np.asarray(d_img, dtype=np.float32) / 255.0
        else:
            self._depth = _build_3d_depth_map(self.out_size, self.face_meta)

        # 预计算坐标网格与局部五官权重（避免每帧重复计算）
        s = self.out_size
        ys, xs = np.mgrid[0:s, 0:s].astype(np.float32)
        self._xs = xs
        self._ys = ys
        xn = xs / float(s)
        yn = ys / float(s)
        self._xn = xn
        self._yn = yn

        cx = float(self.face_meta.get("cx", 0.5))
        eye_y = float(self.face_meta.get("eye_y", 0.355))
        mouth_y = float(self.face_meta.get("mouth_y", 0.535))
        rx = float(self.face_meta.get("rx", 0.21))

        # 下颌/嘴部变形权重（集中在口唇下方到下巴，柔和过渡零接缝）
        self._jaw_weight = np.exp(
            -(((xn - cx) / (rx * 0.58)) ** 2 + ((yn - (mouth_y + 0.045)) / 0.068) ** 2)
        ).astype(np.float32)
        # 唇缝内部微暗影权重（模拟说话张嘴时的口腔深度）
        self._lip_cavity = np.exp(
            -(((xn - cx) / (rx * 0.26)) ** 2 + ((yn - (mouth_y + 0.008)) / 0.018) ** 2)
        ).astype(np.float32)
        # 眨眼区域权重（双眼中线水平带）
        left_eye = np.exp(-(((xn - (cx - rx * 0.36)) / 0.048) ** 2 + ((yn - eye_y) / 0.024) ** 2))
        right_eye = np.exp(-(((xn - (cx + rx * 0.36)) / 0.048) ** 2 + ((yn - eye_y) / 0.024) ** 2))
        self._eye_weight = np.clip(left_eye + right_eye, 0.0, 1.0).astype(np.float32)
        self._eye_y_px = eye_y * s

        # 3D 立体轮廓光梯度（左右方向随转头动态变化）
        self._rim_grad = ((xn - 0.5) * 2.0 * self._depth).astype(np.float32)
        # 演播室柔和暗角
        vig = 1.0 - 0.16 * np.clip(((xn - 0.5) * 2.0) ** 2 + ((yn - 0.5) * 2.0) ** 2 - 0.45, 0.0, 1.0)
        self._vignette = vig[:, :, None].astype(np.float32)
        self._mask_cache: dict[int, Image.Image] = {}

    def render_frame(self, t: float, envelope: float, speaking: bool = True,
                     nod: float = 0.0, card_bg: bool = True, rounded: int = 32) -> Image.Image:
        s = self.out_size
        amp = max(0.0, min(1.0, float(envelope))) if speaking else 0.0

        # 1) 3D 视差转头（Yaw/Pitch/呼吸微缩放）
        yaw = math.sin(t * 1.15) * 0.020 + math.sin(t * 0.43) * 0.009
        pitch = math.sin(t * 1.85) * 0.008 + float(nod) * 0.018
        breath_scale = 1.0 + math.sin(t * 2.1) * 0.005 + amp * 0.004

        depth_rel = self._depth - 0.32
        dx = -yaw * s * depth_rel
        dy = -pitch * s * depth_rel

        # 轻微呼吸中心缩放
        map_x = (self._xs - s * 0.5) / breath_scale + s * 0.5 + dx
        map_y = (self._ys - s * 0.5) / breath_scale + s * 0.5 + dy

        # 2) 音频驱动下颌/口型微动（采样源坐标上移 → 视觉上下唇/下巴自然向下张开）
        if amp > 0.04:
            jaw_drop = amp * (s * 0.020)
            map_y = map_y - self._jaw_weight * jaw_drop

        # 3) 自然眨眼（每 4.1 秒眨一次，0.16s 闭合恢复）
        blink_cycle = 4.1
        bp = t % blink_cycle
        if bp > blink_cycle - 0.16:
            blink = math.sin((blink_cycle - bp) / 0.16 * math.pi)
            map_y = map_y - self._eye_weight * ((self._ys - self._eye_y_px) * 0.42 * blink)

        warped = _bilinear_sample(self._src_arr, map_x, map_y)

        # 4) 张嘴唇缝微暗影 + 动态 3D 轮廓光
        if amp > 0.08:
            cavity = (1.0 - self._lip_cavity * (0.42 * amp))[:, :, None]
            warped = warped * cavity

        rim = 1.0 + (self._rim_grad * (yaw * 4.5))[:, :, None]
        warped = np.clip(warped * rim * self._vignette, 0.0, 255.0).astype(np.uint8)
        out = Image.fromarray(warped, mode="RGB").convert("RGBA")

        # 5) 演播室 3D 细边框与说话声波光环
        d = ImageDraw.Draw(out, "RGBA")
        accent = (216, 162, 74)
        border_alpha = int(135 + 115 * amp) if speaking else 95
        if card_bg and rounded > 0:
            mask = self._mask_cache.get(rounded)
            if mask is None:
                mask = Image.new("L", (s, s), 0)
                ImageDraw.Draw(mask).rounded_rectangle([0, 0, s - 1, s - 1], radius=rounded, fill=255)
                self._mask_cache[rounded] = mask
            out.putalpha(mask)
            d = ImageDraw.Draw(out, "RGBA")
            d.rounded_rectangle([2, 2, s - 3, s - 3], radius=max(4, rounded - 2),
                                outline=(*accent, border_alpha), width=3)
            # 说话状态右下角微光指示条
            if speaking and amp > 0.06:
                bar_w = int(18 + 36 * amp)
                d.rounded_rectangle([s - bar_w - 14, s - 14, s - 14, s - 8], radius=3,
                                    fill=(*accent, int(170 + 80 * amp)))
        return out


def create_3d_avatar_from_photo(img_path: Path, name: str = "我的 3D 数字人") -> dict:
    """从单张人像照片自动创建真人 3D 数字人（生成标准人像、3D 深度图与动态 WebP 预览）。"""
    _ensure_dir()
    aid = f"av3d_{uuid.uuid4().hex[:10]}"
    ad = AVATARS_DIR / aid
    ad.mkdir(parents=True, exist_ok=True)

    with Image.open(img_path) as im:
        portrait, face_meta = _smart_square_portrait(im, size=512)

    src_path = ad / "source.png"
    portrait.save(src_path, "PNG")
    # 缩略图
    portrait.resize((240, 240), Image.LANCZOS).save(ad / "thumb.jpg", "JPEG", quality=88)

    depth = _build_3d_depth_map(512, face_meta)
    np.save(ad / "depth.npy", depth)

    meta = {
        "id": aid,
        "name": (name or "我的 3D 数字人").strip()[:32],
        "engine": "local_3d",
        "face": face_meta,
        "created_at": round(time.time(), 2),
    }
    (ad / "meta.json").write_text(json.dumps(meta, ensure_ascii=False, indent=2), "utf-8")

    # 立即生成 2 秒 12fps 3D 动态预览（WebP 动画，展示 3D 转头 + 眨眼 + 开口说话）
    renderer = Photo3DAvatarRenderer(aid, size=240)
    frames: list[Image.Image] = []
    n_frames = 24
    for i in range(n_frames):
        t = i / 12.0
        env = 0.25 + 0.55 * abs(math.sin(t * 5.2))
        nod = 0.3 * math.sin(t * 4.0) * env
        fr = renderer.render_frame(t, env, speaking=True, nod=nod, card_bg=True, rounded=24)
        frames.append(fr)
    preview_path = ad / "preview.webp"
    try:
        frames[0].save(
            preview_path,
            format="WEBP",
            save_all=True,
            append_images=frames[1:],
            duration=83,
            loop=0,
            quality=82,
        )
    except Exception:
        # 兜底静态 PNG
        frames[0].save(ad / "preview.png", format="PNG")

    items = _load_index()
    items.insert(0, meta)
    _save_index(items)

    return {
        **meta,
        "thumb_url": f"/api/avatars/{aid}/thumb",
        "preview_url": f"/api/avatars/{aid}/preview",
    }
