"""LLM 多厂商接入层（借鉴 MoneyPrinterTurbo 的 provider 思路）。

所有厂商统一走 OpenAI 兼容的 /chat/completions 接口，内置常见厂商的
Base URL 与默认模型预设；Ollama 本地模型同样走 /v1 兼容端点。
"""
from __future__ import annotations

import json
import re
import time
import urllib.error
import urllib.request

from .config import load_settings

# 厂商预设：id -> {name, base_url, models, vision_models, needs_key, desc}
LLM_PROVIDERS: list[dict] = [
    {"id": "deepseek", "name": "DeepSeek", "base_url": "https://api.deepseek.com/v1",
     "models": ["deepseek-chat", "deepseek-reasoner"], "vision_models": [], "needs_key": True,
     "desc": "性价比高，中文文案强"},
    {"id": "qwen", "name": "通义千问（阿里百炼）", "base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1",
     "models": ["qwen-plus", "qwen-max", "qwen-turbo"],
     "vision_models": ["qwen-vl-max", "qwen-vl-plus", "qwen2.5-vl-72b-instruct"], "needs_key": True,
     "desc": "中文理解好，支持 Qwen-VL 视觉识别"},
    {"id": "moonshot", "name": "Kimi（月之暗面）", "base_url": "https://api.moonshot.cn/v1",
     "models": ["moonshot-v1-8k", "moonshot-v1-32k", "kimi-k2-0711-preview"],
     "vision_models": ["moonshot-v1-8k-vision-preview"], "needs_key": True,
     "desc": "长文本、文案自然"},
    {"id": "zhipu", "name": "智谱 GLM", "base_url": "https://open.bigmodel.cn/api/paas/v4",
     "models": ["glm-4-flash", "glm-4-plus", "glm-4-air"],
     "vision_models": ["glm-4v-flash", "glm-4v-plus"], "needs_key": True,
     "desc": "glm-4-flash / glm-4v-flash 免费额度多"},
    {"id": "siliconflow", "name": "硅基流动 SiliconFlow", "base_url": "https://api.siliconflow.cn/v1",
     "models": ["Qwen/Qwen2.5-72B-Instruct", "deepseek-ai/DeepSeek-V3"],
     "vision_models": ["Qwen/Qwen2.5-VL-72B-Instruct", "Qwen/Qwen2-VL-72B-Instruct"], "needs_key": True,
     "desc": "聚合多种开源文本与视觉模型"},
    {"id": "volcengine", "name": "火山方舟（豆包）", "base_url": "https://ark.cn-beijing.volces.com/api/v3",
     "models": ["doubao-1-5-pro-32k-250115", "doubao-1-5-lite-32k-250115"],
     "vision_models": ["doubao-1-5-vision-pro-32k-250115"], "needs_key": True,
     "desc": "豆包模型，支持视觉理解（需填接入点或模型 ID）"},
    {"id": "openai", "name": "OpenAI", "base_url": "https://api.openai.com/v1",
     "models": ["gpt-4o-mini", "gpt-4o", "gpt-4.1-mini"],
     "vision_models": ["gpt-4o-mini", "gpt-4o"], "needs_key": True,
     "desc": "通用与多模态视觉能力强"},
    {"id": "mimo", "name": "小米 MiMo", "base_url": "https://api.xiaomimimo.com/v1",
     "models": ["mimo-v2.6-flash", "mimo-v2.6-pro", "mimo-v2.6-pro-ultraspeed"],
     "vision_models": ["mimo-v2.6-pro"], "needs_key": True,
     "desc": "MiMo 大模型，响应快"},
    {"id": "ollama", "name": "Ollama 本地模型", "base_url": "http://127.0.0.1:11434/v1",
     "models": ["qwen2.5:7b", "llama3.1:8b", "qwen2.5:3b"],
     "vision_models": ["qwen2.5vl:7b", "llava:7b"], "needs_key": False,
     "desc": "完全离线，本机跑文本/视觉模型（需先 ollama pull）"},
    {"id": "custom", "name": "自定义（OpenAI 兼容）", "base_url": "",
     "models": [], "vision_models": [], "needs_key": False, "desc": "任意 OpenAI 兼容接口"},
]

PROVIDER_MAP = {p["id"]: p for p in LLM_PROVIDERS}


def list_providers() -> list[dict]:
    return LLM_PROVIDERS


def resolve_llm_config(override: dict | None = None) -> dict:
    """合并 settings.llm 与传入覆盖，返回 {provider, base_url, api_key, model}。"""
    s = load_settings()["llm"]
    cfg = {
        "provider": s.get("provider") or "custom",
        "base_url": (s.get("base_url") or "").strip(),
        "api_key": (s.get("api_key") or "").strip(),
        "model": (s.get("model") or "").strip(),
    }
    if override:
        for k in ("provider", "base_url", "api_key", "model"):
            if override.get(k) is not None and str(override.get(k)).strip() != "":
                cfg[k] = str(override[k]).strip()
    # 若只选了厂商没填 base_url，用预设
    if not cfg["base_url"] and cfg["provider"] in PROVIDER_MAP:
        cfg["base_url"] = PROVIDER_MAP[cfg["provider"]]["base_url"]
    if not cfg["model"] and cfg["provider"] in PROVIDER_MAP and PROVIDER_MAP[cfg["provider"]]["models"]:
        cfg["model"] = PROVIDER_MAP[cfg["provider"]]["models"][0]
    return cfg


def is_llm_ready(override: dict | None = None) -> bool:
    cfg = resolve_llm_config(override)
    if not cfg["base_url"] or not cfg["model"]:
        return False
    prov = PROVIDER_MAP.get(cfg["provider"], {})
    if prov.get("needs_key", True) and not cfg["api_key"]:
        return False
    return True


def resolve_vision_config(override: dict | None = None) -> dict:
    """解析视觉理解模型配置：未单独填 provider/base_url/api_key 时自动复用 llm 配置。"""
    all_s = load_settings()
    vs = all_s.get("vision") or {}
    llm_cfg = resolve_llm_config()
    enabled = bool(vs.get("enabled", True))
    prov = (vs.get("provider") or "").strip() or llm_cfg["provider"]
    base_url = (vs.get("base_url") or "").strip()
    api_key = (vs.get("api_key") or "").strip()
    model = (vs.get("model") or "").strip()
    if override:
        if "enabled" in override:
            enabled = bool(override["enabled"])
        for k, val in override.items():
            if val is not None and str(val).strip() != "":
                if k == "provider":
                    prov = str(val).strip()
                elif k == "base_url":
                    base_url = str(val).strip()
                elif k == "api_key":
                    api_key = str(val).strip()
                elif k == "model":
                    model = str(val).strip()
    if not base_url:
        if prov == llm_cfg["provider"] and llm_cfg["base_url"]:
            base_url = llm_cfg["base_url"]
        elif prov in PROVIDER_MAP:
            base_url = PROVIDER_MAP[prov]["base_url"]
    if not api_key and prov == llm_cfg["provider"]:
        api_key = llm_cfg["api_key"]
    if not model and prov in PROVIDER_MAP and PROVIDER_MAP[prov].get("vision_models"):
        model = PROVIDER_MAP[prov]["vision_models"][0]
    return {"enabled": enabled, "provider": prov, "base_url": base_url, "api_key": api_key, "model": model}


def is_vision_ready(override: dict | None = None) -> bool:
    cfg = resolve_vision_config(override)
    if not cfg.get("enabled", True):
        return False
    if not cfg["base_url"] or not cfg["model"]:
        return False
    prov = PROVIDER_MAP.get(cfg["provider"], {})
    if prov.get("needs_key", True) and not cfg["api_key"]:
        return False
    return True


def chat_vision(prompt: str, image_b64_list: list[str], *, system: str = "",
                override: dict | None = None, temperature: float = 0.3,
                max_tokens: int = 500, timeout: int = 90) -> str:
    """调用 OpenAI 兼容多模态视觉接口（image_url base64）。"""
    cfg = resolve_vision_config(override)
    if not cfg["base_url"] or not cfg["model"]:
        raise RuntimeError("未配置视觉理解模型（请在设置中配置支持视觉的模型）")
    content: list[dict] = [{"type": "text", "text": prompt}]
    for b64 in image_b64_list:
        content.append({"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64}"}})
    messages: list[dict] = []
    if system:
        messages.append({"role": "system", "content": system})
    messages.append({"role": "user", "content": content})
    return chat(messages, override=cfg, temperature=temperature, max_tokens=max_tokens, timeout=timeout)


def _endpoint(base_url: str) -> str:
    b = base_url.rstrip("/")
    if b.endswith("/chat/completions"):
        return b
    if b.endswith("/v1") or b.endswith("/v4") or b.endswith("/v3"):
        return b + "/chat/completions"
    return b + "/v1/chat/completions"


def chat(messages: list[dict], *, override: dict | None = None, temperature: float = 0.8,
         max_tokens: int | None = None, timeout: int = 120,
         json_mode: bool = False) -> str:
    """调用 OpenAI 兼容 chat/completions，返回 assistant 文本。失败抛 RuntimeError。"""
    cfg = resolve_llm_config(override)
    if not cfg["base_url"] or not cfg["model"]:
        raise RuntimeError("未配置大模型（provider/base_url/model）")
    payload: dict = {
        "model": cfg["model"],
        "messages": messages,
        "temperature": temperature,
    }
    if max_tokens:
        payload["max_tokens"] = max_tokens
    if json_mode:
        payload["response_format"] = {"type": "json_object"}
    headers = {"Content-Type": "application/json"}
    if cfg["api_key"]:
        headers["Authorization"] = f"Bearer {cfg['api_key']}"
    url = _endpoint(cfg["base_url"])
    if not url.startswith(("http://", "https://")):
        raise RuntimeError("大模型 Base URL 必须以 http:// 或 https:// 开头")
    opener = urllib.request.OpenerDirector()
    for h in (
        urllib.request.UnknownHandler(),
        urllib.request.HTTPHandler(),
        urllib.request.HTTPSHandler(),
        urllib.request.HTTPErrorProcessor(),
        urllib.request.HTTPDefaultErrorHandler(),
    ):
        opener.add_handler(h)
    last_err = ""
    for attempt in range(3):
        try:
            req = urllib.request.Request(
                url, data=json.dumps(payload).encode("utf-8"), headers=headers, method="POST")
            with opener.open(req, timeout=timeout) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            msg = data["choices"][0]["message"]
            content = msg.get("content") or ""
            if isinstance(content, list):  # 某些兼容层返回分段
                content = "".join(p.get("text", "") for p in content if isinstance(p, dict))
            return content.strip()
        except urllib.error.HTTPError as e:
            body = ""
            try:
                body = e.read().decode("utf-8", "ignore")[:400]
            except Exception:
                pass
            last_err = f"HTTP {e.code}: {body}"
            if e.code in (400, 401, 403, 404):
                break
            time.sleep(1.2 * (attempt + 1))
        except Exception as e:
            last_err = str(e)
            time.sleep(1.2 * (attempt + 1))
    raise RuntimeError(f"大模型调用失败：{last_err}")


def strip_markdown(text: str) -> str:
    """去掉模型可能返回的 markdown 标记。"""
    t = re.sub(r"```.*?```", "", text, flags=re.S)
    lines = []
    for line in t.splitlines():
        line = line.strip()
        line = re.sub(r"^#{1,6}\s*", "", line)
        line = re.sub(r"^[-*•]\s*", "", line)
        line = re.sub(r"^\d+[.、）)]\s*", "", line)
        line = line.replace("**", "").replace("__", "")
        if line:
            lines.append(line)
    return "\n".join(lines)


def test_connection(override: dict | None = None) -> dict:
    """测试连通性，返回 {ok, reply, error}。"""
    try:
        reply = chat([{"role": "user", "content": "只回复两个字：正常"}],
                     override=override, max_tokens=200, timeout=45)
        return {"ok": True, "reply": (reply or "连接正常")[:60]}
    except Exception as e:
        return {"ok": False, "error": str(e)[:300]}
