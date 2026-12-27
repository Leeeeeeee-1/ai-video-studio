"""TTS 配音与字幕时间轴：edge-tts（默认/免费/多音色+词级时间）/ macOS say 兜底 / OpenAI TTS 可选。"""
from __future__ import annotations

import asyncio
import base64
import json
import re
import subprocess
import time
import urllib.request
from pathlib import Path

from . import cancel
from .config import ffmpeg_exe, load_settings
from .ffmpeg_utils import probe_media, run

FF = ffmpeg_exe()

VOICES = [
    {"id": "zh-CN-XiaoxiaoNeural", "name": "晓晓", "gender": "female", "desc": "温暖自然，最通用", "engine": "edge"},
    {"id": "zh-CN-XiaoyiNeural", "name": "晓伊", "gender": "female", "desc": "活泼亲切，适合生活类", "engine": "edge"},
    {"id": "zh-CN-YunxiNeural", "name": "云希", "gender": "male", "desc": "阳光稳重，适合知识/产品", "engine": "edge"},
    {"id": "zh-CN-YunyangNeural", "name": "云扬", "gender": "male", "desc": "专业播音腔，适合新闻/企业", "engine": "edge"},
    {"id": "zh-CN-YunjianNeural", "name": "云健", "gender": "male", "desc": "浑厚有力，适合宣传片", "engine": "edge"},
    {"id": "zh-CN-XiaomengNeural", "name": "晓梦", "gender": "female", "desc": "温柔甜美", "engine": "edge"},
    {"id": "zh-CN-YunxiaNeural", "name": "云夏", "gender": "male", "desc": "少年感，轻松活泼", "engine": "edge"},
    {"id": "zh-CN-liaoning-XiaobeiNeural", "name": "晓北", "gender": "female", "desc": "东北口音，幽默接地气", "engine": "edge"},
    {"id": "zh-CN-shaanxi-XiaoniNeural", "name": "晓妮", "gender": "female", "desc": "陕西口音", "engine": "edge"},
    {"id": "zh-TW-HsiaoChenNeural", "name": "曉臻", "gender": "female", "desc": "台湾女声", "engine": "edge"},
    {"id": "zh-HK-HiuMaanNeural", "name": "曉曼", "gender": "female", "desc": "粤语女声", "engine": "edge"},
    {"id": "en-US-JennyNeural", "name": "Jenny", "gender": "female", "desc": "English female", "engine": "edge"},
    {"id": "en-US-GuyNeural", "name": "Guy", "gender": "male", "desc": "English male", "engine": "edge"},
    # 小米 MiMo TTS（预置音色，需 MiMo Key）
    {"id": "mimo:mimo_default", "name": "MiMo 默认", "gender": "female", "desc": "小米 MiMo 默认音色", "engine": "mimo"},
    {"id": "mimo:冰糖", "name": "MiMo 冰糖", "gender": "female", "desc": "小米 MiMo 女声", "engine": "mimo"},
    {"id": "mimo:茉莉", "name": "MiMo 茉莉", "gender": "female", "desc": "小米 MiMo 女声", "engine": "mimo"},
    {"id": "mimo:苏打", "name": "MiMo 苏打", "gender": "male", "desc": "小米 MiMo 男声", "engine": "mimo"},
    {"id": "mimo:白桦", "name": "MiMo 白桦", "gender": "male", "desc": "小米 MiMo 男声", "engine": "mimo"},
    {"id": "mimo:Mia", "name": "MiMo Mia", "gender": "female", "desc": "小米 MiMo 英文女声", "engine": "mimo"},
    {"id": "mimo:Chloe", "name": "MiMo Chloe", "gender": "female", "desc": "小米 MiMo 英文女声", "engine": "mimo"},
    {"id": "mimo:Milo", "name": "MiMo Milo", "gender": "male", "desc": "小米 MiMo 英文男声", "engine": "mimo"},
    {"id": "mimo:Dean", "name": "MiMo Dean", "gender": "male", "desc": "小米 MiMo 英文男声", "engine": "mimo"},
    # macOS 本地兜底（离线）
    {"id": "say:zh_CN", "name": "系统中文女声", "gender": "female", "desc": "macOS 离线兜底", "engine": "system"},
]

MIMO_VOICES = ["mimo_default", "冰糖", "茉莉", "苏打", "白桦", "Mia", "Chloe", "Milo", "Dean"]
MIMO_DEFAULT_MODEL = "mimo-v2.5-tts"
MIMO_BASE = "https://api.xiaomimimo.com/v1/chat/completions"


def _is_edge_voice(voice: str) -> bool:
    """判断是否 edge-tts 风格音色名（如 zh-CN-XiaoxiaoNeural / en-US-JennyNeural）。"""
    return bool(voice) and voice.endswith("Neural") and "-" in voice


def _rate_pct(rate: str) -> int:
    try:
        r = str(rate).replace("%", "").replace("+", "").strip()
        return int(float(r))
    except Exception:
        return 0


async def _edge_synth(text: str, voice: str, rate: str, out_mp3: Path) -> list[dict]:
    """edge-tts 合成，返回词级时间戳 [{text, start, end}]（毫秒）。"""
    import edge_tts

    rate_s = rate if rate.startswith(("+", "-")) else f"+{rate.split('%')[0]}%"
    if not rate_s.endswith("%"):
        rate_s += "%"
    comm = edge_tts.Communicate(text, voice, rate=rate_s)
    boundaries: list[dict] = []
    with open(out_mp3, "wb") as f:
        async for ch in comm.stream():
            if ch["type"] == "audio":
                f.write(ch["data"])
            elif ch["type"] == "WordBoundary":
                boundaries.append({
                    "text": ch["text"],
                    "start": ch["offset"] / 10000.0,
                    "end": (ch["offset"] + ch["duration"]) / 10000.0,
                })
    return boundaries


def _edge_synth_with_retry(text: str, voice: str, rate: str, out_mp3: Path,
                           attempts: int = 3, timeout: float = 90.0) -> list[dict]:
    """edge-tts 网络调用：带单句超时与重试（网络抖动时不至于整句失败回退系统语音）。"""
    last: Exception | None = None
    for i in range(attempts):
        cancel.check()
        try:
            return asyncio.run(asyncio.wait_for(_edge_synth(text, voice, rate, out_mp3), timeout))
        except cancel.Cancelled:
            raise
        except Exception as e:  # 超时/网络错误/空响应
            last = e
            try:
                if out_mp3.exists() and out_mp3.stat().st_size < 200:
                    out_mp3.unlink()
            except Exception:
                pass
            if i + 1 < attempts:
                cancel.check()
                time.sleep(1.0 * (i + 1))
    raise RuntimeError(f"edge-tts 重试 {attempts} 次仍失败: {last}")


def _say_synth(text: str, out_aiff: Path, rate: int = 180, voice: str = "Tingting") -> None:
    """macOS say 兜底合成。"""
    import shutil
    if not shutil.which("say"):
        raise RuntimeError("当前系统不支持 macOS say 命令（请使用 edge-tts 或配置云端 TTS）")
    r = subprocess.run(["say", "-v", voice, "-r", str(rate), "-o", str(out_aiff), text],
                       capture_output=True, text=True, timeout=300)
    if r.returncode != 0:
        raise RuntimeError(f"say 合成失败: {r.stderr[:300]}")


# ----------------------------- 多厂商 TTS（借鉴 MoneyPrinterTurbo 的 provider 方案） -----------------------------

def _open_http(req: urllib.request.Request, timeout: int = 120, attempts: int = 3) -> bytes:
    """带瞬时错误（429/5xx/网络抖动）自动重试与取消检查的 HTTP 请求。"""
    from . import http_utils
    return http_utils.open_with_retry(req, timeout=timeout, attempts=attempts)


def _http_post(url: str, payload: dict, headers: dict, timeout: int = 120) -> bytes:
    from . import http_utils
    return http_utils.post_json(url, payload, headers, timeout=timeout, attempts=3)


def _azure_tts(text: str, out_mp3: Path, rate: str, cfg: dict) -> None:
    """Azure Speech REST：SSML 合成。"""
    key, region = (cfg.get("azure_key") or "").strip(), (cfg.get("azure_region") or "").strip()
    if not key or not region:
        raise RuntimeError("Azure TTS 未配置 key/region")
    voice = cfg.get("azure_voice") or "zh-CN-XiaoxiaoNeural"
    lang = "-".join(voice.split("-")[:2]) if "-" in voice else "zh-CN"
    rate_pct = _rate_pct(rate)
    rate_s = f"{rate_pct:+d}%"
    from xml.sax.saxutils import escape
    ssml = (f'<speak version="1.0" xmlns="http://www.w3.org/2001/10/synthesis" xml:lang="{escape(lang)}">'
            f'<voice name="{escape(voice)}"><prosody rate="{rate_s}">{escape(text)}</prosody></voice></speak>')
    url = f"https://{region}.tts.speech.microsoft.com/cognitiveservices/v1"
    req = urllib.request.Request(
        url, data=ssml.encode("utf-8"), method="POST",
        headers={"Ocp-Apim-Subscription-Key": key, "Content-Type": "application/ssml+xml",
                 "X-Microsoft-OutputFormat": "audio-24khz-48kbitrate-mono-mp3",
                 "User-Agent": "video-studio"})
    out_mp3.write_bytes(_open_http(req, timeout=120))


def _minimax_tts(text: str, out_mp3: Path, rate: str, cfg: dict) -> None:
    """MiniMax t2a_v2（返回 hex 音频）。"""
    key = (cfg.get("minimax_key") or "").strip()
    if not key:
        raise RuntimeError("MiniMax TTS 未配置 key")
    url = "https://api.minimaxi.com/v1/t2a_v2"
    payload = {
        "model": cfg.get("minimax_model") or "speech-02-hd",
        "text": text,
        "stream": False,
        "voice_setting": {"voice_id": cfg.get("minimax_voice") or "male-qn-qingse",
                          "speed": max(0.5, min(2.0, 1.0 + _rate_pct(rate) / 100.0)),
                          "vol": 1.0, "pitch": 0},
        "audio_setting": {"sample_rate": 32000, "bitrate": 128000, "format": "mp3", "channel": 1},
    }
    data = json.loads(_http_post(url, payload, {"Authorization": f"Bearer {key}"}, 180).decode("utf-8"))
    if data.get("base_resp", {}).get("status_code") not in (0, None):
        raise RuntimeError(f"MiniMax 错误: {data.get('base_resp')}")
    hex_audio = (data.get("data") or {}).get("audio")
    if not hex_audio:
        raise RuntimeError("MiniMax 返回空音频")
    out_mp3.write_bytes(bytes.fromhex(hex_audio))


def _elevenlabs_tts(text: str, out_mp3: Path, cfg: dict) -> None:
    key = (cfg.get("elevenlabs_key") or "").strip()
    if not key:
        raise RuntimeError("ElevenLabs TTS 未配置 key")
    voice = cfg.get("elevenlabs_voice") or "21m00Tcm4TlvDq8ikWAM"
    model = cfg.get("elevenlabs_model") or "eleven_multilingual_v2"
    url = f"https://api.elevenlabs.io/v1/text-to-speech/{voice}?output_format=mp3_44100_128"
    payload = {"text": text, "model_id": model,
               "voice_settings": {"stability": 0.5, "similarity_boost": 0.75}}
    out_mp3.write_bytes(_http_post(url, payload, {"xi-api-key": key}, 180))


def _siliconflow_tts(text: str, out_mp3: Path, rate: str, cfg: dict) -> None:
    key = (cfg.get("siliconflow_key") or "").strip()
    if not key:
        raise RuntimeError("硅基流动 TTS 未配置 key")
    url = "https://api.siliconflow.cn/v1/audio/speech"
    payload = {"model": cfg.get("siliconflow_model") or "FunAudioLLM/CosyVoice2-0.5B",
               "input": text,
               "voice": cfg.get("siliconflow_voice") or "FunAudioLLM/CosyVoice2-0.5B:alex",
               "response_format": "mp3",
               "speed": max(0.5, min(2.0, 1.0 + _rate_pct(rate) / 100.0))}
    out_mp3.write_bytes(_http_post(url, payload, {"Authorization": f"Bearer {key}"}, 180))


def _fish_tts(text: str, out_mp3: Path, rate: str, cfg: dict) -> None:
    key = (cfg.get("fish_key") or "").strip()
    if not key:
        raise RuntimeError("Fish Audio TTS 未配置 key")
    url = "https://api.fish.audio/v1/tts"
    ref = (cfg.get("fish_voice") or "").strip() or None
    payload = {"text": text, "reference_id": ref,
               "format": "mp3", "mp3_bitrate": 128,
               "prosody": {"speed": max(0.5, min(2.0, 1.0 + _rate_pct(rate) / 100.0))}}
    payload = {k: v for k, v in payload.items() if v is not None}
    headers = {"Authorization": f"Bearer {key}"}
    model = (cfg.get("fish_model") or "").strip()
    if model:
        headers["model"] = model
    out_mp3.write_bytes(_http_post(url, payload, headers, 180))


def _mimo_tts(text: str, out_mp3: Path, cfg: dict, voice: str | None = None,
              reference_b64: str | None = None, ref_format: str = "mp3") -> None:
    """小米 MiMo TTS：OpenAI 兼容 /chat/completions，文本放 assistant 消息，音频在 message.audio.data。

    - 预置音色：voice 传音色名（mimo_default / 冰糖 / 茉莉 / 苏打 / 白桦 / Mia / Chloe / Milo / Dean）
    - 声音克隆：voice 传 data URL（data:audio/mp3;base64,<参考音频>），模型用 mimo-v2.5-tts-voiceclone
    - 注意：MiMo 接口不支持语速参数，rate 由调用方忽略
    """
    key = (cfg.get("mimo_key") or "").strip()
    if not key:
        raise RuntimeError("MiMo TTS 未配置 key（设置 → 声音克隆 填小米 MiMo API Key）")
    if reference_b64:
        model = "mimo-v2.5-tts-voiceclone"
        voice_val = f"data:audio/{ref_format};base64,{reference_b64}"
    else:
        model = (cfg.get("mimo_tts_model") or MIMO_DEFAULT_MODEL).strip() or MIMO_DEFAULT_MODEL
        voice_val = (voice or cfg.get("mimo_voice") or "mimo_default").strip() or "mimo_default"
    payload = {
        "model": model,
        "messages": [
            {"role": "user", "content": "请用自然、清晰、适合短视频旁白的语气朗读。"},
            {"role": "assistant", "content": text},
        ],
        "audio": {"format": "mp3", "voice": voice_val},
    }
    data = json.loads(_http_post(MIMO_BASE, payload, {"Authorization": f"Bearer {key}"}, 180).decode("utf-8"))
    if isinstance(data, dict) and data.get("error"):
        raise RuntimeError(f"MiMo TTS 错误: {data['error']}")
    try:
        audio = data["choices"][0]["message"].get("audio") or {}
        b64 = audio.get("data") if isinstance(audio, dict) else None
    except Exception:
        b64 = None
    if not b64:
        raise RuntimeError(f"MiMo TTS 返回空音频: {str(data)[:200]}")
    out_mp3.write_bytes(base64.b64decode(b64))


def _system_say_to_mp3(text: str, out_mp3: Path, rate: str, voice: str = "zh_CN") -> None:
    """macOS say 系统语音 → mp3（离线兜底）。"""
    aiff = out_mp3.with_suffix(".aiff")
    vmap = {"zh_CN": "Tingting", "zh_TW": "Meijia"}
    try:
        _say_synth(text, aiff, rate=180 + _rate_pct(rate), voice=vmap.get(voice, "Tingting"))
        r = run([FF, "-hide_banner", "-loglevel", "error", "-y", "-i", str(aiff),
                 "-ar", "44100", "-ac", "1", "-b:a", "128k", str(out_mp3)], timeout=300)
        if r.returncode != 0:
            raise RuntimeError(f"aiff 转 mp3 失败: {r.stderr[-300:]}")
    finally:
        try:
            aiff.unlink()
        except Exception:
            pass


def _openai_tts(text: str, out_mp3: Path, cfg: dict | None = None, voice: str = "alloy") -> None:
    s = cfg if cfg is not None else load_settings()["tts"]
    base = (s.get("openai_base_url") or "").rstrip("/")
    key = s.get("openai_api_key") or ""
    model = s.get("openai_model") or "tts-1"
    if not base or not key:
        raise RuntimeError("OpenAI TTS 未配置")
    if not base.startswith(("http://", "https://")):
        raise RuntimeError("OpenAI TTS Base URL 必须以 http:// 或 https:// 开头")
    url = base + ("/audio/speech" if base.endswith("/v1") else "/v1/audio/speech")
    payload = {"model": model, "input": text, "voice": voice, "response_format": "mp3"}
    req = urllib.request.Request(url, data=json.dumps(payload).encode("utf-8"), headers={
        "Content-Type": "application/json", "Authorization": f"Bearer {key}"}, method="POST")
    out_mp3.write_bytes(_open_http(req, timeout=120))


def _split_proportional(text: str, duration_ms: float, max_chars: int = 16) -> list[dict]:
    """无词级时间戳时，按字符比例切分字幕块。"""
    clean = re.sub(r"\s+", "", text)
    if not clean:
        return [{"text": text, "start": 0, "end": duration_ms}]
    # 先按标点/长度切成块
    pieces: list[str] = []
    buf = ""
    for ch in text:
        buf += ch
        if ch in "，。！？；、,.!?;…" or len(buf) >= max_chars:
            pieces.append(buf)
            buf = ""
    if buf.strip():
        pieces.append(buf)
    total_chars = sum(len(p) for p in pieces) or 1
    t = 0.0
    out = []
    for p in pieces:
        seg_d = duration_ms * len(p) / total_chars
        out.append({"text": p.strip(), "start": round(t, 0), "end": round(t + seg_d, 0)})
        t += seg_d
    return out


def _group_words(words: list[dict], max_chars: int = 16) -> list[dict]:
    """把词级时间戳合并为适合显示的字幕块（按长度/标点/停顿切分）。"""
    if not words:
        return []
    chunks: list[dict] = []
    cur_start, cur_end, cur_text = None, None, ""
    for w in words:
        gap = (w["start"] - cur_end) if cur_end is not None else 0
        if cur_text and (len(cur_text) + len(w["text"]) > max_chars or gap > 450):
            chunks.append({"text": cur_text.strip(), "start": round(cur_start, 0), "end": round(cur_end, 0)})
            cur_text = ""
        if cur_start is None or not cur_text:
            cur_start = w["start"]
            cur_text = w["text"]
        else:
            cur_text += w["text"]
        cur_end = w["end"]
    if cur_text.strip():
        chunks.append({"text": cur_text.strip(), "start": round(cur_start, 0), "end": round(cur_end, 0)})
    # 超长的块按标点/字数再拆成小块（保留原块起始时间偏移）
    out = []
    for c in chunks:
        if len(c["text"]) > max_chars * 1.4:
            offset = c["start"]
            for sub in _split_proportional(c["text"], c["end"] - c["start"], max_chars):
                out.append({
                    "text": sub["text"],
                    "start": round(offset + sub["start"], 0),
                    "end": round(offset + sub["end"], 0),
                })
        else:
            out.append(c)
    return out


def audio_is_reusable(seg: dict, voice: str, rate: str) -> bool:
    """判断旧配音是否可复用：必须文案相同、音色与语速一致、文件仍存在。

    旧数据没有 audio_voice 字段时视为不匹配（重新合成一次，保证音色正确）。
    """
    if not seg.get("audio_path") or float(seg.get("audio_duration") or 0) <= 0:
        return False
    if (seg.get("audio_voice") or "") != (voice or "") or (seg.get("audio_rate") or "") != (rate or ""):
        return False
    return True


def synthesize_segment(text: str, voice: str, rate: str, out_dir: Path, seg_id: str,
                       engine: str | None = None, cfg_override: dict | None = None) -> dict:
    """合成单句配音，返回 {audio_path, duration, chunks:[{text,start,end}]}。

    start/end 单位为秒，相对本句开头。
    """
    out_dir.mkdir(parents=True, exist_ok=True)
    s = load_settings()["tts"]
    if cfg_override:
        for k, v in cfg_override.items():
            if v is not None and str(v).strip() != "" and str(v) != "***":
                s[k] = v
    eng = engine or s.get("engine") or "edge"
    if voice.startswith("say:"):
        eng, voice = "system", voice.split(":", 1)[1]
    # 支持 voice 前缀指定厂商，如 "minimax:male-qn-qingse" / "elevenlabs:<id>" / "azure:zh-CN-YunxiNeural"
    for prov in ("minimax", "elevenlabs", "azure", "siliconflow", "fish", "mimo"):
        if voice.startswith(prov + ":"):
            eng, voice = prov, voice.split(":", 1)[1]
            break
    # 选了厂商专属音色时，把 voice 写入该厂商对应的配置字段；
    # 但若传入的是 Edge 风格音色（如 zh-CN-XiaoxiaoNeural）而引擎不是 edge，则忽略它，用该引擎自己的默认音色
    _VOICE_FIELD = {"minimax": "minimax_voice", "elevenlabs": "elevenlabs_voice", "azure": "azure_voice",
                    "siliconflow": "siliconflow_voice", "fish": "fish_voice", "mimo": "mimo_voice"}
    if voice and eng in _VOICE_FIELD and not _is_edge_voice(voice):
        s = {**s, _VOICE_FIELD[eng]: voice}
    elif eng in _VOICE_FIELD and _is_edge_voice(voice):
        voice = s.get(_VOICE_FIELD[eng]) or ""
    mp3 = out_dir / f"{seg_id}.mp3"
    wav = out_dir / f"{seg_id}.wav"
    if wav.exists():
        wav.unlink()

    words: list[dict] = []
    # MiMo 克隆音色：voice id 形如 mimo:<saved_ref_file>，取保存的参考音频走 voiceclone
    mimo_ref_b64 = None
    mimo_ref_fmt = "wav"
    if eng == "mimo" and voice and not voice.startswith("data:"):
        from . import voice_clone as _vc
        rec = _vc.get_voice(f"mimo:{voice}") or _vc.get_voice(voice)
        if rec and rec.get("provider") == "mimo":
            refp = _vc.reference_path(rec)
            if refp and refp.exists():
                mimo_ref_b64 = base64.b64encode(refp.read_bytes()).decode()
                mimo_ref_fmt = refp.suffix.lower().lstrip(".") or "wav"
    try:
        if eng == "openai":
            _openai_tts(text, mp3, s, voice=voice if not voice.startswith("zh-") else "alloy")
        elif eng == "azure":
            _azure_tts(text, mp3, rate, s)
        elif eng == "minimax":
            _minimax_tts(text, mp3, rate, s)
        elif eng == "elevenlabs":
            _elevenlabs_tts(text, mp3, s)
        elif eng == "siliconflow":
            _siliconflow_tts(text, mp3, rate, s)
        elif eng == "fish":
            _fish_tts(text, mp3, rate, s)
        elif eng == "mimo":
            if mimo_ref_b64:
                _mimo_tts(text, mp3, s, reference_b64=mimo_ref_b64, ref_format=mimo_ref_fmt)
            else:
                _mimo_tts(text, mp3, s, voice=voice or None)
        elif eng == "system":
            _system_say_to_mp3(text, mp3, rate, voice)
        else:
            words = _edge_synth_with_retry(text, voice, rate, mp3)
            if mp3.stat().st_size < 200:
                raise RuntimeError("edge-tts 返回空音频")
    except cancel.Cancelled:
        raise
    except Exception as e:
        # 兜底：edge 失败时换 macOS 系统语音；云厂商配置错误直接抛出便于排查
        if eng == "edge":
            try:
                _system_say_to_mp3(text, mp3, rate, "zh_CN")
                words = []
            except Exception as e2:
                raise RuntimeError(f"TTS 失败: edge-tts({e}) / 系统语音({e2})")
        else:
            raise RuntimeError(f"TTS 失败（{eng}）：{e}")

    # 统一转成 44.1k 单声道 wav，便于拼接和振幅分析
    try:
        r = run([FF, "-hide_banner", "-loglevel", "error", "-y", "-i", str(mp3),
                 "-ar", "44100", "-ac", "1", "-c:a", "pcm_s16le", str(wav)], timeout=300)
        if r.returncode != 0 or not wav.exists():
            raise RuntimeError(f"音频转码失败: {r.stderr[-300:]}")
    finally:
        try:
            mp3.unlink(missing_ok=True)
        except Exception:
            pass
    info = probe_media(wav)
    duration = float(info.get("duration") or 0.0)

    if words:
        chunks = _group_words(words)
        # 词级时间戳换算成秒，并保证不超出音频时长
        chunks = [{"text": c["text"], "start": c["start"] / 1000.0,
                   "end": min(c["end"] / 1000.0, duration)} for c in chunks]
    else:
        chunks = [{"text": c["text"], "start": c["start"] / 1000.0,
                   "end": c["end"] / 1000.0} for c in _split_proportional(text, duration * 1000)]
    chunks = _normalize_chunks(chunks, duration)
    return {"audio_path": str(wav), "duration": round(duration, 3), "chunks": chunks}


def _normalize_chunks(chunks: list[dict], duration: float) -> list[dict]:
    """清洗字幕块：去掉空文本，保证时间单调递增、不重叠、不越界且每个块时长 > 0。"""
    if not chunks or duration <= 0:
        return []
    out: list[dict] = []
    prev_end = 0.0
    for c in chunks:
        text = (c.get("text") or "").strip().strip("，。、；,;")
        if not text:
            continue
        start = max(prev_end, min(float(c.get("start", prev_end)), duration))
        end = min(float(c.get("end", duration)), duration)
        if end <= start:
            end = min(duration, start + 0.2)
        if end <= start:
            continue
        out.append({"text": text, "start": round(start, 3), "end": round(end, 3)})
        prev_end = end
    if out:
        out[-1]["end"] = round(duration, 3)
    # 合并过短碎片（如“有时候”），让字幕节奏更自然连贯
    merged: list[dict] = []
    i = 0
    while i < len(out):
        cur = dict(out[i])
        if (
            len(cur["text"]) < 6
            and i + 1 < len(out)
            and len(cur["text"]) + len(out[i + 1]["text"]) <= 15
        ):
            nxt = out[i + 1]
            cur["text"] = cur["text"] + " " + nxt["text"]
            cur["end"] = nxt["end"]
            i += 2
        else:
            i += 1
        merged.append(cur)
    return merged


def audio_envelope(wav_path: Path, step: float = 0.04) -> list[float]:
    """提取音频 RMS 包络（0~1），用于数字人口型同步。"""
    import numpy as np
    from .ffmpeg_utils import run_bytes
    sr = 22050
    rc, stdout, _ = run_bytes([FF, "-hide_banner", "-loglevel", "error", "-i", str(wav_path),
                               "-ac", "1", "-ar", str(sr), "-f", "s16le", "-"], timeout=300)
    if rc != 0 or not stdout:
        return []
    usable = len(stdout) // 2 * 2
    if usable == 0:
        return []
    samples = np.frombuffer(stdout[:usable], dtype=np.int16).astype(np.float32)
    n = max(1, int(sr * step))
    full_chunks = len(samples) // n
    out_arr_parts: list[np.ndarray] = []
    if full_chunks > 0:
        blocks = samples[: full_chunks * n].reshape(full_chunks, n)
        out_arr_parts.append(np.sqrt(np.mean(blocks * blocks, axis=1)) / 32768.0)
    rem = samples[full_chunks * n:]
    if len(rem) > 0:
        out_arr_parts.append(np.array([float(np.sqrt(np.mean(rem * rem))) / 32768.0], dtype=np.float32))
    if not out_arr_parts:
        return []
    out_arr = np.concatenate(out_arr_parts) if len(out_arr_parts) > 1 else out_arr_parts[0]
    mx = float(np.max(out_arr)) if len(out_arr) > 0 else 0.0
    if mx > 0:
        out_arr = np.minimum(1.0, (out_arr / mx) ** 0.65)
    return out_arr.tolist()


def audio_viseme_features(wav_path: Path, step: float = 0.04) -> tuple[list[float], list[float]]:
    """提取双通道口型声学特征 (jaw_open, lip_spread)：
    - jaw_open (0..1)：低中频元音能量驱动下颌垂直张合
    - lip_spread (-1..+1)：高频频谱比重驱动嘴角横向舒展(>0，如 i/e/s) 与聚拢(<0，如 o/u)
    """
    import numpy as np
    from .ffmpeg_utils import run_bytes

    sr = 22050
    rc, stdout, _ = run_bytes([
        FF, "-hide_banner", "-loglevel", "error", "-i", str(wav_path),
        "-ac", "1", "-ar", str(sr), "-f", "s16le", "-",
    ], timeout=300)
    if rc != 0 or not stdout:
        return [], []
    usable = len(stdout) // 2 * 2
    if usable == 0:
        return [], []
    samples = np.frombuffer(stdout[:usable], dtype=np.int16).astype(np.float32) / 32768.0
    n = max(64, int(sr * step))
    pad_len = (-len(samples)) % n
    if pad_len:
        samples = np.pad(samples, (0, pad_len))
    num_frames = len(samples) // n
    if num_frames <= 0:
        return [], []

    blocks = samples.reshape(num_frames, n)
    rms = np.sqrt(np.mean(blocks * blocks, axis=1))
    win = np.hanning(n).astype(np.float32)[None, :]
    spec = np.abs(np.fft.rfft(blocks * win, axis=1)) / max(1.0, float(n) * 0.25)
    freqs = np.fft.rfftfreq(n, d=1.0 / sr)

    low_mask = (freqs >= 120.0) & (freqs <= 950.0)
    high_mask = (freqs >= 1200.0) & (freqs <= 4500.0)
    e_low = np.sqrt(np.mean(spec[:, low_mask] ** 2, axis=1)) if np.any(low_mask) else rms
    e_high = np.sqrt(np.mean(spec[:, high_mask] ** 2, axis=1)) if np.any(high_mask) else np.zeros_like(rms)

    # 归一化各通道能量，使低频开口元音张口更大、高频齿音/扁唇音保持适度微张
    mx_rms = float(np.max(rms)) if len(rms) else 0.0
    rms_norm = (rms / mx_rms) if mx_rms > 1e-6 else np.zeros_like(rms)
    mx_low = float(np.max(e_low)) if len(e_low) else 0.0
    low_norm = (e_low / mx_low) if mx_low > 1e-6 else rms_norm

    jaw_raw = 0.62 * low_norm + 0.38 * rms_norm
    mx_jaw = float(np.max(jaw_raw)) if len(jaw_raw) else 0.0
    if mx_jaw > 1e-6:
        jaw = np.minimum(1.0, (jaw_raw / mx_jaw) ** 0.65)
    else:
        jaw = np.zeros_like(jaw_raw)

    # 嘴角横向开合：高频占比高 -> 横向展唇(+1，如 i/e/s)；低频圆唇元音占比高 -> 拢唇(-1，如 o/u)
    bright_ratio = e_high / (e_low + e_high + 1e-6)
    spread = np.clip((bright_ratio - 0.32) * 3.2, -1.0, 1.0)
    # 仅对真实静音帧归零，保留高频齿音与扁唇元音的展唇特征
    spread = np.where(rms_norm > 0.05, spread, 0.0)
    return jaw.astype(np.float32).tolist(), spread.astype(np.float32).tolist()

