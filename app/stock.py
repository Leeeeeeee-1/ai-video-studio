"""在线素材库：Pexels / Pixabay 按关键词搜索视频与图片并下载（借鉴 MoneyPrinterTurbo 的素材源方案）。"""
from __future__ import annotations

import ipaddress
import json
import re
import socket
import urllib.parse
import urllib.request
from pathlib import Path

from .config import load_settings
from .store import asset_dir, new_id

class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    """重定向前再次校验目标 URL，防止跳转到内网或非 HTTP(S) 协议。"""
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        _validate_public_url(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _build_http_opener() -> urllib.request.OpenerDirector:
    """仅注册 http/https 处理器（不注册 FileHandler/FTPHandler），杜绝 file:// 等协议。"""
    opener = urllib.request.OpenerDirector()
    for handler in (
        urllib.request.UnknownHandler(),
        urllib.request.HTTPHandler(),
        urllib.request.HTTPSHandler(),
        _SafeRedirectHandler(),
        urllib.request.HTTPErrorProcessor(),
        urllib.request.HTTPDefaultErrorHandler(),
    ):
        opener.add_handler(handler)
    return opener


_HTTP_OPENER = _build_http_opener()


def _validate_public_url(url: str) -> str:
    """校验下载 URL 仅允许公网 http/https，防止 file:// 和内网 SSRF。"""
    parsed = urllib.parse.urlparse((url or "").strip())
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ValueError("不支持的下载链接协议")
    host = parsed.hostname
    if host.lower() in ("localhost",):
        raise ValueError("不允许访问本地地址")
    try:
        infos = socket.getaddrinfo(host, parsed.port or (443 if parsed.scheme == "https" else 80), type=socket.SOCK_STREAM)
    except OSError as e:
        raise ValueError(f"无法解析主机名: {host}") from e
    for _, _, _, _, sockaddr in infos:
        ip = ipaddress.ip_address(sockaddr[0])
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_multicast or ip.is_reserved or ip.is_unspecified:
            raise ValueError("不允许访问内网或保留地址")
    return url


def _get_json(url: str, headers: dict | None = None, timeout: int = 30) -> dict:
    _validate_public_url(url)
    req = urllib.request.Request(url, headers={"User-Agent": "video-studio/1.0", **(headers or {})})
    with _HTTP_OPENER.open(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _download(url: str, dst: Path, timeout: int = 180) -> None:
    _validate_public_url(url)
    req = urllib.request.Request(url, headers={"User-Agent": "video-studio/1.0"})
    with _HTTP_OPENER.open(req, timeout=timeout) as resp, open(dst, "wb") as f:
        while True:
            chunk = resp.read(1 << 16)
            if not chunk:
                break
            f.write(chunk)


def search_pexels_videos(query: str, orientation: str = "landscape", per_page: int = 12,
                         min_duration: int = 4) -> list[dict]:
    key = (load_settings()["stock"].get("pexels_key") or "").strip()
    if not key:
        raise RuntimeError("未配置 Pexels API Key（设置 → 在线素材）")
    params = {"query": query, "per_page": per_page}
    if orientation in ("landscape", "portrait", "square"):
        params["orientation"] = orientation
    url = "https://api.pexels.com/videos/search?" + urllib.parse.urlencode(params)
    data = _get_json(url, {"Authorization": key})
    out = []
    for v in data.get("videos", []):
        dur = float(v.get("duration") or 0)
        if dur < min_duration:
            continue
        # 选最合适的 mp4 版本（宽 ≤ 1920）
        files = sorted(v.get("video_files") or [], key=lambda f: (f.get("width") or 0))
        best = None
        for f in files:
            if f.get("file_type") == "video/mp4" and (f.get("width") or 0) <= 1920:
                best = f
        best = best or (files[-1] if files else None)
        if not best:
            continue
        out.append({
            "provider": "pexels", "id": str(v.get("id")), "duration": dur,
            "width": v.get("width"), "height": v.get("height"),
            "url": best.get("link"), "thumb": v.get("image"),
            "query": query,
        })
    return out


def search_pixabay_videos(query: str, orientation: str = "landscape", per_page: int = 12,
                          min_duration: int = 4) -> list[dict]:
    key = (load_settings()["stock"].get("pixabay_key") or "").strip()
    if not key:
        raise RuntimeError("未配置 Pixabay API Key（设置 → 在线素材）")
    params = {"q": query, "video_type": "all", "per_page": per_page, "key": key}
    if orientation in ("landscape", "portrait"):
        params["orientation"] = orientation
    url = "https://pixabay.com/api/videos/?" + urllib.parse.urlencode(params)
    data = _get_json(url)
    out = []
    for v in data.get("hits", []):
        dur = float(v.get("duration") or 0)
        if dur < min_duration:
            continue
        videos = v.get("videos") or {}
        best = videos.get("large") or videos.get("medium") or videos.get("small")
        if not best or not best.get("url"):
            continue
        thumb = best.get("thumbnail") or (f"https://i.vimeocdn.com/video/{v['picture_id']}_640x360.jpg" if v.get("picture_id") else None)
        out.append({
            "provider": "pixabay", "id": str(v.get("id")), "duration": dur,
            "width": best.get("width"), "height": best.get("height"),
            "url": best.get("url"), "thumb": thumb,
            "query": query,
        })
    return out


def search_stock(query: str, orientation: str = "landscape", per_page: int = 12) -> list[dict]:
    """依次尝试已配置的素材源（Pexels 优先），返回结果列表。"""
    s = load_settings()["stock"]
    has_key = bool(s.get("pexels_key") or s.get("pixabay_key"))
    if not has_key:
        raise RuntimeError("未配置在线素材 Key：请到右上角 ⚙ 设置 → 在线素材，填写 Pexels 或 Pixabay 的免费 API Key")
    errors = []
    if s.get("pexels_key"):
        try:
            r = search_pexels_videos(query, orientation, per_page)
            if r:
                return r
        except Exception as e:
            errors.append(f"pexels: {e}")
    if s.get("pixabay_key"):
        try:
            r = search_pixabay_videos(query, orientation, per_page)
            if r:
                return r
        except Exception as e:
            errors.append(f"pixabay: {e}")
    if errors:
        raise RuntimeError("；".join(errors))
    return []


def download_to_project(pid: str, item: dict) -> Path:
    """下载在线素材到项目 assets 目录，返回本地路径。"""
    adir = asset_dir(pid)
    ext = ".mp4" if "video" in (item.get("url") or "") or item.get("duration") else ".jpg"
    dst = adir / f"{new_id('stock')}{ext}"
    _download(item["url"], dst)
    return dst


def broll_queries_for_property(info: dict) -> list[str]:
    """根据房源信息推导 b-roll 搜索词（小区环境/周边/城市等空镜）。"""
    points = re.split(r"[,，、;；\s]+", info.get("highlights") or "")
    qs = []
    for p in points:
        p = p.strip()
        if p and any(k in p for k in ("地铁", "学区", "公园", "商圈", "江景", "海景", "山景", "园林")):
            qs.append(p)
    if not qs:
        qs = ["现代小区 航拍", "城市天际线", "住宅小区 绿化"]
    return qs[:3]


def auto_add_broll(pid: str, proj_assets: list, info: dict, count: int = 3) -> list:
    """为房源项目自动补充 b-roll 在线素材并加入项目（失败静默）。"""
    from .store import probe_and_import
    s = load_settings()["stock"]
    if not (s.get("pexels_key") or s.get("pixabay_key")):
        return []
    added = []
    queries = broll_queries_for_property(info)
    for q in queries:
        if len(added) >= count:
            break
        try:
            results = search_stock(q, orientation="landscape", per_page=6)
        except Exception:
            continue
        for it in results[:1]:
            tmp = None
            try:
                tmp = download_to_project(pid, it)
                asset = probe_and_import(pid, tmp, f"空镜_{q}.mp4")
                asset.tags = list(dict.fromkeys((asset.tags or []) + ["在线素材", "空镜"]))
                proj_assets.append(asset)
                added.append(asset)
            except Exception:
                continue
            finally:
                if tmp is not None:
                    try:
                        tmp.unlink(missing_ok=True)
                    except Exception:
                        pass
    return added
