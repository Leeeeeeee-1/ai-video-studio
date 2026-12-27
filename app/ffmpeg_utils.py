"""ffmpeg 封装：探测、缩略图、裁剪、转码、字幕等基础操作。"""
from __future__ import annotations

import re
import subprocess
import time
from pathlib import Path

from . import cancel
from .config import ffmpeg_exe

FF = ffmpeg_exe()


def run(cmd: list[str], cwd: str | Path | None = None, timeout: int = 3600) -> subprocess.CompletedProcess:
    """执行命令。若当前线程的任务被取消（cancel 事件），会终止子进程并抛 cancel.Cancelled。"""
    if cancel.get_event() is None:
        return subprocess.run(cmd, cwd=cwd, capture_output=True, text=True,
                              encoding="utf-8", errors="replace", timeout=timeout)
    # 绑定在任务线程上：用 Popen 轮询，取消时终止子进程
    proc = subprocess.Popen(cmd, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            text=True, encoding="utf-8", errors="replace")
    deadline = time.monotonic() + timeout if timeout else None
    while True:
        try:
            out, err = proc.communicate(timeout=0.25)
            return subprocess.CompletedProcess(cmd, proc.returncode, out, err)
        except subprocess.TimeoutExpired:
            if cancel.get_event().is_set():
                proc.kill()
                try:
                    proc.communicate(timeout=2)
                except Exception:
                    pass
                raise cancel.Cancelled("任务已取消")
            if deadline and time.monotonic() > deadline:
                proc.kill()
                proc.communicate()
                raise subprocess.TimeoutExpired(cmd, timeout)


def run_bytes(cmd: list[str], timeout: int = 600) -> tuple[int, bytes, bytes]:
    """二进制安全执行（用于读取 PCM 等原始字节流）。支持任务取消。"""
    ev = cancel.get_event()
    if ev is None:
        p = subprocess.run(cmd, capture_output=True, timeout=timeout)
        return p.returncode, p.stdout, p.stderr
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    deadline = time.monotonic() + timeout if timeout else None
    while True:
        try:
            out, err = proc.communicate(timeout=0.25)
            return proc.returncode, out, err
        except subprocess.TimeoutExpired:
            if ev.is_set():
                proc.kill()
                try:
                    proc.communicate(timeout=2)
                except Exception:
                    pass
                raise cancel.Cancelled("任务已取消")
            if deadline and time.monotonic() > deadline:
                proc.kill()
                proc.communicate()
                raise subprocess.TimeoutExpired(cmd, timeout)


def probe_media(path: Path) -> dict:
    """用 ffmpeg -i 解析时长/分辨率/fps/音轨。"""
    r = run([FF, "-hide_banner", "-i", str(path)], timeout=60)
    err = r.stderr
    info = {"duration": 0.0, "width": 0, "height": 0, "fps": 0.0, "has_audio": False}
    m = re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", err)
    if m:
        h, mi, s = m.groups()
        info["duration"] = int(h) * 3600 + int(mi) * 60 + float(s)
    m = re.search(r"Video:.*?, (\d{2,5})x(\d{2,5})", err)
    if m:
        info["width"], info["height"] = int(m.group(1)), int(m.group(2))
    m = re.search(r"(\d+(?:\.\d+)?)\s*fps", err)
    if m:
        info["fps"] = float(m.group(1))
    info["has_audio"] = bool(re.search(r"Audio:\s", err))
    return info


def probe_kind(path: Path) -> str:
    """判断是否为纯图片（无视频流）。"""
    r = run([FF, "-hide_banner", "-i", str(path)], timeout=60)
    if "Video:" in r.stderr and "Duration: N/A" in r.stderr:
        return "image"
    return "video"


def make_thumbnail(src: Path, dst: Path, width: int = 320, at: float = 0.0) -> None:
    cmd = [FF, "-hide_banner", "-loglevel", "error", "-y"]
    if at > 0:
        cmd += ["-ss", f"{at:.2f}"]
    cmd += ["-i", str(src), "-frames:v", "1", "-vf", f"scale={width}:-2", str(dst)]
    run(cmd, timeout=120)


def make_audio_waveform_thumb(src: Path, dst: Path) -> None:
    """音频素材生成波形缩略图（绿色波形的黑底图）。"""
    cmd = [
        FF, "-hide_banner", "-loglevel", "error", "-y", "-i", str(src),
        "-filter_complex",
        "[0:a]showwavespic=s=320x180:colors=#38C172:scale=lin[wave]",
        "-map", "[wave]", "-frames:v", "1", str(dst),
    ]
    run(cmd, timeout=120)
    if not dst.exists():
        # 兜底：用 lavfi 生成占位图
        run([FF, "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi", "-i",
             "color=c=0x1B2433:s=320x180", "-frames:v", "1", str(dst)], timeout=60)
