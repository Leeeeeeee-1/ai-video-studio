"""AI 自动统一色调引擎：基于参考帧与目标素材的色彩分布统计，自动生成标准 3D `.cube` LUT 查找表。

特性：
- 零额外重型依赖（纯 NumPy + Pillow），生成标准 Iridas `.cube` 3D LUT（兼容 FFmpeg `lut3d`、剪映、达芬奇、Premiere）
- 在感知亮度/色度空间对齐白平衡、色温与对比度，带高光/暗部柔和滚降，避免肤色偏色或高光过曝
- 支持可调融合强度 `strength`（默认 0.78），解决白天/夜晚、多机位色温割裂问题
"""
from __future__ import annotations

import hashlib
import tempfile
from pathlib import Path

import numpy as np
from PIL import Image

from .config import ffmpeg_exe
from .ffmpeg_utils import run as ff_run

FF = ffmpeg_exe()


def extract_keyframe_image(media_path: Path, kind: str, at_sec: float = 0.5) -> Image.Image | None:
    """从图片或视频提取用于色彩统计的代表帧（缩小至 160x160 加速计算）。"""
    if not media_path or not media_path.exists():
        return None
    try:
        if kind == "image":
            with Image.open(media_path) as im:
                return im.convert("RGB").resize((160, 160), Image.BILINEAR)
        with tempfile.TemporaryDirectory() as td:
            fp = Path(td) / "kf.jpg"
            r = ff_run([
                FF, "-hide_banner", "-loglevel", "error", "-y",
                "-ss", f"{max(0.0, float(at_sec)):.2f}", "-i", str(media_path),
                "-frames:v", "1", "-vf", "scale=160:160:force_original_aspect_ratio=increase,crop=160:160",
                str(fp),
            ], timeout=45)
            if r.returncode == 0 and fp.exists() and fp.stat().st_size > 0:
                with Image.open(fp) as im:
                    return im.convert("RGB").copy()
    except Exception:
        return None
    return None


def _rgb_to_opponent(rgb01: np.ndarray) -> np.ndarray:
    """将归一化 RGB (0..1) 转换到近似感知亮度-红绿-黄蓝对手色彩空间（类似 Lab，纯线性可逆）。"""
    r = rgb01[..., 0]
    g = rgb01[..., 1]
    b = rgb01[..., 2]
    luma = 0.299 * r + 0.587 * g + 0.114 * b
    rg = r - g
    yb = 0.5 * (r + g) - b
    return np.stack([luma, rg, yb], axis=-1)


def _opponent_to_rgb(opp: np.ndarray) -> np.ndarray:
    """_rgb_to_opponent 的精确逆变换。"""
    luma = opp[..., 0]
    rg = opp[..., 1]
    yb = opp[..., 2]
    # luma = 0.299*r + 0.587*g + 0.114*b
    # rg = r - g => r = g + rg
    # yb = 0.5*(r + g) - b = g + 0.5*rg - b => b = g + 0.5*rg - yb
    # 代入 luma: luma = 0.299*(g+rg) + 0.587*g + 0.114*(g+0.5*rg-yb) = g + 0.356*rg - 0.114*yb
    g = luma - 0.356 * rg + 0.114 * yb
    r = g + rg
    b = g + 0.5 * rg - yb
    return np.clip(np.stack([r, g, b], axis=-1), 0.0, 1.0)


def _channel_stats(img: Image.Image) -> tuple[np.ndarray, np.ndarray]:
    """计算图像在对手色彩空间中的鲁棒均值与标准差（剔除 2%~98% 极端过曝/死黑像素）。"""
    arr = np.asarray(img.convert("RGB").resize((128, 128), Image.BILINEAR), dtype=np.float32) / 255.0
    opp = _rgb_to_opponent(arr).reshape(-1, 3)
    means = np.empty(3, dtype=np.float32)
    stds = np.empty(3, dtype=np.float32)
    for c in range(3):
        lo, hi = np.percentile(opp[:, c], [2.0, 98.0])
        clipped = np.clip(opp[:, c], lo, hi)
        means[c] = float(clipped.mean())
        stds[c] = max(0.025, float(clipped.std()))
    return means, stds


def generate_color_match_lut(
    ref_img: Image.Image,
    src_img: Image.Image,
    dst_cube: Path,
    size: int = 17,
    strength: float = 0.78,
) -> Path:
    """根据参考帧 ref_img 与源帧 src_img 自动生成标准 3D `.cube` LUT 文件。"""
    n = max(9, min(33, int(size)))
    alpha = max(0.0, min(1.0, float(strength)))
    ref_mean, ref_std = _channel_stats(ref_img)
    src_mean, src_std = _channel_stats(src_img)

    # 限制对比度与色度缩放倍率，避免低饱和素材被过度拉伸产生噪点
    scale = np.clip(ref_std / src_std, 0.72, 1.38)
    # 亮度缩放更保守，色温/色调偏移更充分
    scale[0] = float(np.clip(scale[0], 0.82, 1.22))

    grid = np.linspace(0.0, 1.0, n, dtype=np.float32)
    # 标准 Iridas .cube 顺序：B 最外层、G 中层、R 最内层
    bb, gg, rr = np.meshgrid(grid, grid, grid, indexing="ij")
    rgb_cube = np.stack([rr, gg, bb], axis=-1).reshape(-1, 3)

    opp = _rgb_to_opponent(rgb_cube)
    shifted = (opp - src_mean[None, :]) * scale[None, :] + ref_mean[None, :]
    mapped_rgb = _opponent_to_rgb(shifted)

    # 极暗部与极高光柔和滚降，保护纯黑/纯白锚点不漂移
    luma = opp[:, 0:1]
    roll = np.clip(np.minimum(luma / 0.08, (1.0 - luma) / 0.08), 0.15, 1.0)
    eff_alpha = alpha * roll
    out_rgb = np.clip(rgb_cube * (1.0 - eff_alpha) + mapped_rgb * eff_alpha, 0.0, 1.0)

    dst_cube.parent.mkdir(parents=True, exist_ok=True)
    lines = [
        'TITLE "AI Video Studio Auto Color Match LUT"',
        f"LUT_3D_SIZE {n}",
        "DOMAIN_MIN 0.0 0.0 0.0",
        "DOMAIN_MAX 1.0 1.0 1.0",
    ]
    lines.extend(f"{r:.6f} {g:.6f} {b:.6f}" for r, g, b in out_rgb)
    dst_cube.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return dst_cube


def build_cached_match_lut(
    ref_path: Path,
    ref_kind: str,
    src_path: Path,
    src_kind: str,
    cache_dir: Path,
    *,
    src_at_sec: float = 0.5,
    strength: float = 0.78,
) -> Path | None:
    """生成并缓存参考帧 → 源素材的 `.cube` LUT 文件，同组合二次渲染直接复用。"""
    if not ref_path or not src_path or not ref_path.exists() or not src_path.exists():
        return None
    if ref_path.resolve() == src_path.resolve():
        return None
    sig = hashlib.sha1(
        f"{ref_path.resolve()}:{ref_path.stat().st_mtime_ns}:"
        f"{src_path.resolve()}:{src_path.stat().st_mtime_ns}:{round(strength, 2)}".encode()
    ).hexdigest()[:14]
    dst = cache_dir / f"match_{sig}.cube"
    if dst.exists() and dst.stat().st_size > 200:
        return dst
    ref_im = extract_keyframe_image(ref_path, ref_kind, at_sec=0.5)
    src_im = extract_keyframe_image(src_path, src_kind, at_sec=src_at_sec)
    if ref_im is None or src_im is None:
        return None
    return generate_color_match_lut(ref_im, src_im, dst, size=17, strength=strength)
