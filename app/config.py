"""全局配置：路径、ffmpeg、字体、AI 引擎设置。"""
from __future__ import annotations

import functools
import json
import os
import threading
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = BASE_DIR / "data"
PROJECTS_DIR = DATA_DIR / "projects"
STATIC_DIR = BASE_DIR / "app" / "static"
SETTINGS_FILE = DATA_DIR / "settings.json"

for d in (DATA_DIR, PROJECTS_DIR):
    d.mkdir(parents=True, exist_ok=True)

DEFAULT_SETTINGS: dict = {
    # 大模型（OpenAI 兼容接口，支持多厂商预设），留空则使用本地规则引擎
    "llm": {
        "provider": "custom",     # deepseek | qwen | moonshot | zhipu | siliconflow | volcengine | openai | ollama | custom
        "base_url": "",
        "api_key": "",
        "model": "",
    },
    # 视觉理解模型（看图/看视频识别内容，留空则自动复用 llm 的厂商与 Key）
    "vision": {
        "enabled": True,
        "provider": "",
        "base_url": "",
        "api_key": "",
        "model": "",
    },
    # TTS 引擎：edge | system | openai | azure | minimax | elevenlabs | siliconflow | fish
    "tts": {
        "engine": "edge",
        "openai_base_url": "",
        "openai_api_key": "",
        "openai_model": "tts-1",
        "azure_key": "",
        "azure_region": "",
        "minimax_key": "",
        "minimax_model": "speech-02-hd",
        "minimax_voice": "male-qn-qingse",
        "elevenlabs_key": "",
        "elevenlabs_model": "eleven_multilingual_v2",
        "elevenlabs_voice": "21m00Tcm4TlvDq8ikWAM",
        "siliconflow_key": "",
        "siliconflow_model": "FunAudioLLM/CosyVoice2-0.5B",
        "siliconflow_voice": "FunAudioLLM/CosyVoice2-0.5B:alex",
        "fish_key": "",
        "fish_voice": "",
        "fish_model": "s2-pro-free",
        "mimo_key": "",
        "mimo_tts_model": "mimo-v2.5-tts",
        "mimo_voice": "mimo_default",
    },
    # 在线素材（Pexels / Pixabay，免费注册获取 Key）
    "stock": {
        "pexels_key": "",
        "pixabay_key": "",
        "auto_broll": False,      # 房源照片之外自动补充相关空镜
        "auto_broll_count": 3,
    },
    # 内置 BGM
    "bgm": {
        "auto": False,            # 自动为成片配背景音乐
        "volume": 0.15,
        "track": "",              # 指定曲目文件名（留空=随机）
    },
    # 数字人外观与驱动引擎（local_3d 开箱即用；可选接入 did / heygen / custom_api 云端高拟真口型）
    "avatar": {
        "provider": "local_3d",   # local_3d | did | custom_api
        "api_key": "",
        "base_url": "",
        "style": "professional",  # professional | casual | tech
        "size": 0.32,             # 占画面高度比例（小窗模式）
        "position": "right-bottom",
        "fullscreen": False,      # 全屏出镜模式
        "enabled": False,         # 默认关闭（实景房源更自然）
    },
    # 输出设置
    "output": {
        "fps": 30,
        "crf": 20,
        "preset": "veryfast",
    },
}

# 常用开源中文字体（自动探测可用项）
CJK_FONT_CANDIDATES = [
    "/System/Library/Fonts/Hiragino Sans GB.ttc",
    "/System/Library/Fonts/STHeiti Medium.ttc",
    "/System/Library/Fonts/PingFang.ttc",
    "/System/Library/Fonts/Supplemental/Songti.ttc",
    "/Library/Fonts/Arial Unicode.ttf",
    "/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
]

FFMPEG_NAME = "ffmpeg"


@functools.lru_cache(maxsize=1)
def find_cjk_font() -> str | None:
    for p in CJK_FONT_CANDIDATES:
        if Path(p).exists():
            return p
    # 兜底：在系统字体目录里找
    for root in ("/System/Library/Fonts", "/Library/Fonts", "/usr/share/fonts"):
        rp = Path(root)
        if not rp.exists():
            continue
        for ext in ("*.ttc", "*.ttf", "*.otf"):
            for f in rp.rglob(ext):
                n = f.name.lower()
                if any(k in n for k in ("hiragino", "pingfang", "heiti", "songti", "noto", "cjk", "wqy")):
                    return str(f)
    return None


# 按文件 mtime 缓存已解析的设置（TTS 每句都会读设置，避免反复读盘/解析）
_SETTINGS_CACHE: dict = {"mtime": None, "data": None}
_SETTINGS_LOCK = threading.RLock()


def _read_settings_file() -> dict:
    with _SETTINGS_LOCK:
        try:
            st = SETTINGS_FILE.stat()
        except OSError:
            return {}
        mtime = st.st_mtime_ns
        if _SETTINGS_CACHE["mtime"] != mtime or _SETTINGS_CACHE["data"] is None:
            try:
                _SETTINGS_CACHE["data"] = json.loads(SETTINGS_FILE.read_text(encoding="utf-8"))
            except Exception:
                _SETTINGS_CACHE["data"] = {}
            _SETTINGS_CACHE["mtime"] = mtime
        return _SETTINGS_CACHE["data"]


def _load_persisted_settings() -> dict:
    """读取持久化设置（不含环境变量覆盖），深拷贝返回。"""
    s = json.loads(json.dumps(DEFAULT_SETTINGS))
    for k, v in _read_settings_file().items():
        if isinstance(v, dict) and isinstance(s.get(k), dict):
            s[k].update(v)
        else:
            s[k] = v
    return s


def load_settings() -> dict:
    """读取设置（深拷贝返回，可安全修改）。按文件 mtime 缓存，文件变更自动失效。"""
    s = _load_persisted_settings()
    # 环境变量覆盖
    env_map = (
        (("llm", "provider"), "LLM_PROVIDER"),
        (("llm", "base_url"), "LLM_BASE_URL"),
        (("llm", "api_key"), "LLM_API_KEY"),
        (("llm", "model"), "LLM_MODEL"),
        (("vision", "provider"), "VISION_PROVIDER"),
        (("vision", "base_url"), "VISION_BASE_URL"),
        (("vision", "api_key"), "VISION_API_KEY"),
        (("vision", "model"), "VISION_MODEL"),
        (("stock", "pexels_key"), "PEXELS_API_KEY"),
        (("stock", "pixabay_key"), "PIXABAY_API_KEY"),
        (("tts", "engine"), "TTS_ENGINE"),
    )
    for (sect, key), env in env_map:
        val = os.environ.get(env)
        if val:
            s[sect][key] = val
    return s


def save_settings(patch: dict) -> dict:
    """原子写入设置文件（仅持久化磁盘设置与 patch，不把环境变量密钥落盘）。"""
    with _SETTINGS_LOCK:
        cur = _load_persisted_settings()
        for k, v in patch.items():
            if isinstance(v, dict) and isinstance(cur.get(k), dict):
                cur[k].update(v)
            else:
                cur[k] = v
        tmp = SETTINGS_FILE.with_name(f"settings.{threading.get_ident()}.tmp")
        tmp.write_text(json.dumps(cur, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(SETTINGS_FILE)
        _SETTINGS_CACHE["mtime"] = None  # 主动失效缓存
    return load_settings()


@functools.lru_cache(maxsize=1)
def ffmpeg_exe() -> str:
    """优先使用 imageio-ffmpeg 自带的 ffmpeg 二进制。"""
    try:
        import imageio_ffmpeg
        exe = imageio_ffmpeg.get_ffmpeg_exe()
        if exe and Path(exe).exists():
            return exe
    except Exception:
        pass
    return FFMPEG_NAME
