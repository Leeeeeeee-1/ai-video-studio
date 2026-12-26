"""声音克隆：上传一段人声录音，克隆成自己的音色，用于房源口播。

支持两家（均用官方克隆 API，已核对文档）：
- Fish Audio：POST https://api.fish.audio/model（multipart，type=tts, train_mode=fast, voices=音频）
  → 返回模型 _id，TTS 时作为 reference_id 使用。
- ElevenLabs：POST https://api.elevenlabs.io/v1/voices/add（multipart，name + files）
  → 返回 voice_id，TTS 时直接作为 voice id 使用。

克隆音色保存到 data/cloned_voices.json，voice id 统一为 `<provider>:<remote_id>`，
tts.synthesize_segment 已支持该前缀写法。
"""
from __future__ import annotations

import json
import mimetypes
import threading
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path

from .config import DATA_DIR, load_settings

VOICES_FILE = DATA_DIR / "cloned_voices.json"
_VOICES_LOCK = threading.RLock()

PROVIDERS = [
    {"id": "fish", "name": "Fish Audio", "key_field": "fish_key", "key_url": "https://fish.audio/go-api",
     "desc": "约 10~30 秒清晰人声，免费额度可试", "engine": "fish"},
    {"id": "elevenlabs", "name": "ElevenLabs", "key_field": "elevenlabs_key", "key_url": "https://elevenlabs.io/app/settings/api-keys",
     "desc": "Instant Voice Cloning，音质好", "engine": "elevenlabs"},
    {"id": "mimo", "name": "小米 MiMo", "key_field": "mimo_key", "key_url": "https://mimo.mi.com/",
     "desc": "参考音频直传即用（mimo-v2.5-tts-voiceclone），无需预建模型", "engine": "mimo"},
]
PROVIDER_MAP = {p["id"]: p for p in PROVIDERS}


def load_voices() -> list[dict]:
    if not VOICES_FILE.exists():
        return []
    try:
        data = json.loads(VOICES_FILE.read_text(encoding="utf-8"))
        return data if isinstance(data, list) else []
    except Exception:
        return []


def save_voices(voices: list[dict]) -> None:
    with _VOICES_LOCK:
        tmp = VOICES_FILE.with_name(f"cloned_voices.{threading.get_ident()}.tmp")
        tmp.write_text(json.dumps(voices, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(VOICES_FILE)


def _safe_header_val(s: str) -> str:
    return str(s).replace("\r", "").replace("\n", "").replace('"', "_")


def _multipart(fields: dict[str, str], files: list[tuple[str, Path]]) -> tuple[bytes, str]:
    boundary = "----vc" + uuid.uuid4().hex
    parts: list[bytes] = []
    for k, v in fields.items():
        parts.append(f"--{boundary}\r\nContent-Disposition: form-data; name=\"{_safe_header_val(k)}\"\r\n\r\n{v}\r\n".encode("utf-8"))
    for field, path in files:
        ctype = mimetypes.guess_type(str(path))[0] or "application/octet-stream"
        parts.append(
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"{_safe_header_val(field)}\"; filename=\"{_safe_header_val(path.name)}\"\r\n"
            f"Content-Type: {ctype}\r\n\r\n".encode("utf-8") + path.read_bytes() + b"\r\n")
    parts.append(f"--{boundary}--\r\n".encode("utf-8"))
    return b"".join(parts), f"multipart/form-data; boundary={boundary}"


def _post_multipart(url: str, fields: dict[str, str], files: list[tuple[str, Path]],
                    headers: dict, timeout: int = 180) -> dict:
    body, ctype = _multipart(fields, files)
    req = urllib.request.Request(url, data=body, method="POST",
                                 headers={"Content-Type": ctype, "User-Agent": "video-studio/1.0", **headers})
    opener = urllib.request.OpenerDirector()
    for h in (
        urllib.request.UnknownHandler(),
        urllib.request.HTTPHandler(),
        urllib.request.HTTPSHandler(),
        urllib.request.HTTPErrorProcessor(),
        urllib.request.HTTPDefaultErrorHandler(),
    ):
        opener.add_handler(h)
    try:
        with opener.open(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", "ignore")
    except urllib.error.HTTPError as e:
        err_body = ""
        try:
            err_body = e.read().decode("utf-8", "ignore")[:300]
        except Exception:
            pass
        raise RuntimeError(f"HTTP {e.code}: {err_body or e.reason}") from e
    try:
        return json.loads(raw)
    except Exception:
        return {"raw": raw[:400]}


def clone_voice(provider: str, name: str, audio_path: Path, text: str | None = None) -> dict:
    """调用厂商克隆 API，保存并返回克隆音色记录。"""
    prov = PROVIDER_MAP.get(provider)
    if not prov:
        raise RuntimeError(f"不支持的克隆厂商：{provider}")
    s = load_settings()["tts"]
    key = (s.get(prov["key_field"]) or "").strip()
    if not key:
        raise RuntimeError(f"未配置 {prov['name']} API Key，请到 ⚙ 设置 → ② 配音 TTS 填写 {prov['name']} Key")
    name = (name or "我的音色").strip()[:40]

    if provider == "fish":
        fields = {"type": "tts", "title": name, "train_mode": "fast", "visibility": "private"}
        if text and text.strip():
            fields["texts"] = json.dumps([text.strip()], ensure_ascii=False)
        data = _post_multipart("https://api.fish.audio/model", fields, [("voices", audio_path)],
                               {"Authorization": f"Bearer {key}"})
        remote_id = data.get("_id") or data.get("id")
        if not remote_id:
            raise RuntimeError(f"Fish Audio 克隆失败：{json.dumps(data, ensure_ascii=False)[:300]}")
    elif provider == "elevenlabs":
        fields = {"name": name, "remove_background_noise": "false"}
        data = _post_multipart("https://api.elevenlabs.io/v1/voices/add", fields, [("files", audio_path)],
                               {"xi-api-key": key})
        remote_id = data.get("voice_id")
        if not remote_id:
            raise RuntimeError(f"ElevenLabs 克隆失败：{json.dumps(data, ensure_ascii=False)[:300]}")
    elif provider == "mimo":
        # MiMo 的 voiceclone 是“每次合成时带参考音频”，不需要预先建模型：
        # 这里先做一次真实试听验证 Key 与参考音频可用，然后保存参考音频文件
        import base64
        from . import tts as tts_mod
        ref_bytes = audio_path.read_bytes()
        ext = audio_path.suffix.lower().lstrip(".") or "wav"
        b64 = base64.b64encode(ref_bytes).decode()
        test_mp3 = audio_path.with_name(audio_path.stem + "_probe.mp3")
        try:
            tts_mod._mimo_tts("欢迎使用我的声音。", test_mp3,
                              {**s, "mimo_key": key}, reference_b64=b64, ref_format=ext)
        except Exception as e:
            raise RuntimeError(f"MiMo 声音克隆校验失败：{e}")
        finally:
            try:
                test_mp3.unlink()
            except Exception:
                pass
        # 保存参考音频到 voice_samples 目录，供后续合成使用
        samples = DATA_DIR / "voice_samples"
        samples.mkdir(parents=True, exist_ok=True)
        rid = uuid.uuid4().hex[:12]
        saved = samples / f"{rid}.{ext}"
        saved.write_bytes(ref_bytes)
        remote_id = saved.name
    else:
        raise RuntimeError(f"不支持的克隆厂商：{provider}")

    rec = {
        "id": f"{provider}:{remote_id}",
        "name": name,
        "provider": provider,
        "engine": prov["engine"],
        "remote_id": remote_id,
        "desc": f"{prov['name']} 克隆音色",
        "created_at": time.time(),
        "sample": str(audio_path.name),
    }
    with _VOICES_LOCK:
        voices = [v for v in load_voices() if v.get("id") != rec["id"]]
        voices.insert(0, rec)
        save_voices(voices)
    return rec


def get_voice(vid: str) -> dict | None:
    for v in load_voices():
        if v.get("id") == vid:
            return v
    return None


def reference_path(rec: dict) -> Path | None:
    """MiMo 克隆音色的参考音频路径。"""
    if rec.get("provider") != "mimo":
        return None
    name = Path(rec.get("remote_id", "")).name
    if not name:
        return None
    p = DATA_DIR / "voice_samples" / name
    return p if p.exists() else None


def delete_voice(vid: str) -> bool:
    with _VOICES_LOCK:
        voices = load_voices()
        victim = next((v for v in voices if v.get("id") == vid), None)
        rest = [v for v in voices if v.get("id") != vid]
        if len(rest) == len(voices):
            return False
        if victim and victim.get("provider") == "mimo":
            try:
                p = reference_path(victim)
                if p:
                    p.unlink(missing_ok=True)
            except Exception:
                pass
        save_voices(rest)
    return True


def as_voice_options() -> list[dict]:
    """转成前端 /api/voices 需要的结构。"""
    out = []
    for v in load_voices():
        out.append({"id": v["id"], "name": v["name"], "gender": "custom",
                    "desc": v.get("desc", "克隆音色"), "engine": v.get("engine", ""),
                    "cloned": True, "provider": v.get("provider", "")})
    return out
