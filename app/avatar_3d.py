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
        # 嘴角横向展唇/拢唇权重（区分扁唇 i/e/s 与圆唇 o/u 音素）
        left_corner = np.exp(-(((xn - (cx - rx * 0.28)) / (rx * 0.26)) ** 2 + ((yn - mouth_y) / 0.032) ** 2))
        right_corner = np.exp(-(((xn - (cx + rx * 0.28)) / (rx * 0.26)) ** 2 + ((yn - mouth_y) / 0.032) ** 2))
        self._lip_corner_weight = np.clip(left_corner + right_corner, 0.0, 1.0).astype(np.float32)
        self._lip_side = np.sign(xn - cx).astype(np.float32)
        # 唇缝内部微暗影权重（模拟说话张嘴时的口腔深度）
        self._lip_cavity = np.exp(
            -(((xn - cx) / (rx * 0.26)) ** 2 + ((yn - (mouth_y + 0.008)) / 0.018) ** 2)
        ).astype(np.float32)
        # 眨眼区域权重（双眼中线水平带）
        left_eye = np.exp(-(((xn - (cx - rx * 0.36)) / 0.048) ** 2 + ((yn - eye_y) / 0.024) ** 2))
        right_eye = np.exp(-(((xn - (cx + rx * 0.36)) / 0.048) ** 2 + ((yn - eye_y) / 0.024) ** 2))
        self._eye_weight = np.clip(left_eye + right_eye, 0.0, 1.0).astype(np.float32)
        self._eye_y_px = eye_y * s
        # 眉毛微动区域权重（重音节轻微扬眉，增强真人说话神态）
        brow_y = max(0.12, eye_y - 0.048)
        left_brow = np.exp(-(((xn - (cx - rx * 0.36)) / 0.056) ** 2 + ((yn - brow_y) / 0.022) ** 2))
        right_brow = np.exp(-(((xn - (cx + rx * 0.36)) / 0.056) ** 2 + ((yn - brow_y) / 0.022) ** 2))
        self._brow_weight = np.clip(left_brow + right_brow, 0.0, 1.0).astype(np.float32)

        # 背景景深虚化层（仅作用于低深度背景区域，突出 3D 主体纵深感）
        blurred_rgb = rgb.filter(ImageFilter.GaussianBlur(max(1.8, s * 0.009)))
        self._bg_blur_arr = np.asarray(blurred_rgb, dtype=np.float32)
        self._fg_alpha = np.clip((self._depth - 0.14) / 0.18, 0.0, 1.0)[:, :, None].astype(np.float32)

        # 3D 立体轮廓光梯度（左右方向随转头动态变化）
        self._rim_grad = ((xn - 0.5) * 2.0 * self._depth).astype(np.float32)
        # 演播室柔和暗角
        vig = 1.0 - 0.16 * np.clip(((xn - 0.5) * 2.0) ** 2 + ((yn - 0.5) * 2.0) ** 2 - 0.45, 0.0, 1.0)
        self._vignette = vig[:, :, None].astype(np.float32)
        self._mask_cache: dict[int, Image.Image] = {}

    def render_frame(self, t: float, envelope: float, speaking: bool = True,
                     nod: float = 0.0, card_bg: bool = True, rounded: int = 32,
                     lip_spread: float = 0.0) -> Image.Image:
        s = self.out_size
        amp = max(0.0, min(1.0, float(envelope))) if speaking else 0.0
        spread = max(-1.0, min(1.0, float(lip_spread))) if speaking else 0.0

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

        # 2) 多频段音素驱动下颌开合 + 嘴角展唇/圆唇变形 + 重音扬眉
        if amp > 0.04:
            # 圆唇音素(spread<0)纵向略增、横向聚拢；展唇音素(spread>0)横向外展、纵向适中
            round_boost = 1.0 - 0.16 * spread
            jaw_drop = amp * round_boost * (s * 0.021)
            map_y = map_y - self._jaw_weight * jaw_drop
            if abs(spread) > 0.03:
                # 采样源坐标向中心偏移 → 视觉上嘴角向外展宽；反之向内拢唇
                corner_shift = spread * (0.35 + 0.65 * amp) * (s * 0.018)
                map_x = map_x - self._lip_side * self._lip_corner_weight * corner_shift
            if amp > 0.32:
                # 说话重音处眉毛轻微上扬（采样源坐标下移 → 视觉上移）
                brow_lift = (amp - 0.32) * (s * 0.012)
                map_y = map_y + self._brow_weight * brow_lift

        # 3) 自然眨眼（每 4.1 秒眨一次，0.16s 闭合恢复）
        blink_cycle = 4.1
        bp = t % blink_cycle
        if bp > blink_cycle - 0.16:
            blink = math.sin((blink_cycle - bp) / 0.16 * math.pi)
            map_y = map_y - self._eye_weight * ((self._ys - self._eye_y_px) * 0.42 * blink)

        fg_warped = _bilinear_sample(self._src_arr, map_x, map_y)
        bg_warped = _bilinear_sample(self._bg_blur_arr, map_x, map_y)
        warped = fg_warped * self._fg_alpha + bg_warped * (1.0 - self._fg_alpha)

        # 4) 张嘴唇缝微暗影 + 动态 3D 轮廓光
        if amp > 0.08:
            cavity_strength = 0.44 * amp * (1.0 - 0.12 * spread)
            cavity = (1.0 - self._lip_cavity * cavity_strength)[:, :, None]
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


def try_render_cloud_avatar_track(
    avatar_id: str | None,
    voice_wav: Path,
    dst_mov: Path,
    out_sz: int,
    fps: int,
    total_dur: float,
    avatar_cfg: dict,
    work: Path,
) -> bool:
    """可选云端高精数字人口型驱动适配器（custom_api / SadTalker / MuseTalk / LivePortrait 自建网关）。

    配置 provider != 'local_3d' 且具备 base_url 时自动调用；若未配置或云端异常则返回 False，由本地 3D 引擎无缝接管。
    """
    import logging
    import httpx
    from .config import ffmpeg_exe
    from .ffmpeg_utils import run as ff_run

    provider = str((avatar_cfg or {}).get("provider") or "local_3d").strip().lower()
    if provider in ("", "local_3d", "local"):
        return False
    if not avatar_id or not voice_wav.exists():
        return False
    src_img = AVATARS_DIR / avatar_id / "source.png"
    if not src_img.exists():
        return False

    base_url = str((avatar_cfg or {}).get("base_url") or "").strip().rstrip("/")
    api_key = str((avatar_cfg or {}).get("api_key") or "").strip()
    logger = logging.getLogger("video_studio")
    raw_mp4 = work / "cloud_avatar_raw.mp4"

    try:
        headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
        if provider == "custom_api":
            if not base_url:
                return False
            endpoint = base_url if base_url.endswith("/talking-head") else f"{base_url}/talking-head"
            with open(src_img, "rb") as img_f, open(voice_wav, "rb") as aud_f:
                resp = httpx.post(
                    endpoint,
                    headers=headers,
                    files={
                        "image": ("source.png", img_f, "image/png"),
                        "audio": ("voice.wav", aud_f, "audio/wav"),
                    },
                    data={"fps": str(fps), "size": str(out_sz)},
                    timeout=180.0,
                )
            if resp.status_code != 200:
                logger.warning("云端数字人接口返回 HTTP %s，自动回退 local_3d", resp.status_code)
                return False
            ct = (resp.headers.get("content-type") or "").lower()
            if "application/json" in ct:
                video_url = (resp.json() or {}).get("video_url") or ""
                if not video_url:
                    return False
                dl = httpx.get(video_url, headers=headers, timeout=180.0)
                if dl.status_code != 200 or not dl.content:
                    return False
                raw_mp4.write_bytes(dl.content)
            else:
                if len(resp.content) < 1000:
                    return False
                raw_mp4.write_bytes(resp.content)
        else:
            logger.warning("未识别的云端数字人 provider=%s，自动回退 local_3d", provider)
            return False

        # 转码为与本地渲染一致的带 Alpha 圆角 ProRes 4444 轨道
        ff = ffmpeg_exe()
        r = ff_run([
            ff, "-hide_banner", "-loglevel", "error", "-y",
            "-i", str(raw_mp4),
            "-vf", f"scale={out_sz}:{out_sz}:force_original_aspect_ratio=increase,crop={out_sz}:{out_sz},fps={fps},format=yuva444p10le",
            "-t", f"{total_dur:.3f}", "-an",
            "-c:v", "prores_ks", "-profile:v", "4444", "-pix_fmt", "yuva444p10le",
            str(dst_mov),
        ], timeout=300)
        return r.returncode == 0 and dst_mov.exists() and dst_mov.stat().st_size > 0
    except Exception as e:
        logger.warning("云端数字人驱动调用失败，自动回退 local_3d: %s", e)
        return False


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

    # 立即生成 2 秒 12fps 3D 动态预览（WebP 动画，展示 3D 转头 + 眨眼 + 多频段音素开口说话）
    renderer = Photo3DAvatarRenderer(aid, size=240)
    frames: list[Image.Image] = []
    n_frames = 24
    for i in range(n_frames):
        t = i / 12.0
        env = 0.25 + 0.55 * abs(math.sin(t * 5.2))
        spread = 0.75 * math.cos(t * 6.5)
        nod = 0.3 * math.sin(t * 4.0) * env
        fr = renderer.render_frame(t, env, speaking=True, nod=nod, card_bg=True, rounded=24, lip_spread=spread)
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
