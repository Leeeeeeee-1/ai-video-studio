"""统一 HTTP 客户端工具：安全协议/重定向校验、瞬时错误重试、任务取消透传。"""
from __future__ import annotations

import ipaddress
import json
import socket
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from . import cancel


def validate_http_url(url: str) -> str:
    """校验 URL 仅允许 http/https 协议。"""
    parsed = urllib.parse.urlparse((url or "").strip())
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ValueError("URL 必须以 http:// 或 https:// 开头")
    return url


def validate_public_url(url: str) -> str:
    """校验 URL 仅允许公网 http/https，防止 file:// 与内网 SSRF。"""
    parsed = urllib.parse.urlparse((url or "").strip())
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ValueError("不支持的下载链接协议")
    host = parsed.hostname
    if host.lower() == "localhost":
        raise ValueError("不允许访问本地地址")
    try:
        infos = socket.getaddrinfo(
            host,
            parsed.port or (443 if parsed.scheme == "https" else 80),
            type=socket.SOCK_STREAM,
        )
    except OSError as e:
        raise ValueError(f"无法解析主机名: {host}") from e
    for _, _, _, _, sockaddr in infos:
        ip = ipaddress.ip_address(sockaddr[0])
        if (
            ip.is_private
            or ip.is_loopback
            or ip.is_link_local
            or ip.is_multicast
            or ip.is_reserved
            or ip.is_unspecified
        ):
            raise ValueError("不允许访问内网或保留地址")
    return url


class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    """重定向前校验目标协议（可选校验公网 IP），杜绝重定向至 file:// 或内网。"""

    def __init__(self, require_public: bool = False):
        self.require_public = require_public

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if self.require_public:
            validate_public_url(newurl)
        else:
            validate_http_url(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def build_http_opener(*, require_public: bool = False) -> urllib.request.OpenerDirector:
    """仅注册 http/https 与安全重定向处理器（不注册 FileHandler/FTPHandler）。"""
    opener = urllib.request.OpenerDirector()
    for handler in (
        urllib.request.UnknownHandler(),
        urllib.request.HTTPHandler(),
        urllib.request.HTTPSHandler(),
        _SafeRedirectHandler(require_public=require_public),
        urllib.request.HTTPErrorProcessor(),
        urllib.request.HTTPDefaultErrorHandler(),
    ):
        opener.add_handler(handler)
    return opener


HTTP_OPENER = build_http_opener(require_public=False)
PUBLIC_HTTP_OPENER = build_http_opener(require_public=True)


def open_with_retry(
    req: urllib.request.Request,
    *,
    timeout: int = 120,
    attempts: int = 3,
    require_public: bool = False,
    retry_delay: float = 1.2,
) -> bytes:
    """执行 HTTP 请求，支持 429/5xx/网络抖动重试与任务取消检查。"""
    if require_public:
        validate_public_url(req.full_url)
    else:
        validate_http_url(req.full_url)
    opener = PUBLIC_HTTP_OPENER if require_public else HTTP_OPENER
    last_err: Exception | None = None
    for attempt in range(max(1, attempts)):
        cancel.check()
        try:
            with opener.open(req, timeout=timeout) as resp:
                return resp.read()
        except cancel.Cancelled:
            raise
        except urllib.error.HTTPError as e:
            body = ""
            try:
                body = e.read().decode("utf-8", "ignore")[:400]
            except Exception:
                pass
            last_err = RuntimeError(f"HTTP {e.code}: {body or e.reason}")
            # 4xx（除 429 限流外）多为鉴权/参数错误，不重试
            if 400 <= e.code < 500 and e.code != 429:
                raise last_err from e
        except Exception as e:
            last_err = e
        if attempt + 1 < attempts:
            cancel.check()
            time.sleep(retry_delay * (attempt + 1))
    raise RuntimeError(f"HTTP 请求失败（重试 {attempts} 次）: {last_err}") from last_err


def post_json(
    url: str,
    payload: dict,
    headers: dict | None = None,
    *,
    timeout: int = 120,
    attempts: int = 3,
    require_public: bool = False,
) -> bytes:
    """POST JSON 并返回原始响应字节。"""
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json", **(headers or {})},
        method="POST",
    )
    return open_with_retry(
        req,
        timeout=timeout,
        attempts=attempts,
        require_public=require_public,
    )


def download_public_file(url: str, dst: Path, *, timeout: int = 180,
                         max_bytes: int = 500 * 1024 * 1024) -> None:
    """安全流式下载公网文件到目标路径（支持任务取消与最大体积限制）。"""
    validate_public_url(url)
    req = urllib.request.Request(url, headers={"User-Agent": "video-studio/1.0"})
    written = 0
    try:
        with PUBLIC_HTTP_OPENER.open(req, timeout=timeout) as resp, open(dst, "wb") as f:
            while True:
                cancel.check()
                chunk = resp.read(1 << 16)
                if not chunk:
                    break
                written += len(chunk)
                if max_bytes and written > max_bytes:
                    raise ValueError(f"下载文件超过最大限制（{max_bytes // (1024 * 1024)} MB）")
                f.write(chunk)
    except Exception:
        dst.unlink(missing_ok=True)
        raise
