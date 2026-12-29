"""AI 文案生成：本地规则引擎（topic→多句口播脚本）+ OpenAI 兼容 LLM 可选接入。"""
from __future__ import annotations

import re



def split_sentences(script: str, max_chars: int = 0) -> list[str]:
    """把文案拆成句子（保留标点），一行一句或多句自动拆。

    当 max_chars > 0 时，过长句子会按逗号/分号进一步拆分为 2.5~3.5 秒的紧凑镜头，避免单镜头停留过久。
    """
    parts: list[str] = []
    for line in script.replace("\r", "\n").split("\n"):
        line = line.strip()
        if not line:
            continue
        # 按中文句末标点拆分，保留标点
        segs = re.findall(r"[^。！？!?…]+[。！？!?…]*", line)
        for s in segs:
            s = s.strip()
            if not s:
                continue
            if max_chars > 0 and len(s) > max_chars:
                clauses = [c.strip() for c in re.findall(r"[^，、；,;]+[，、；,;]*", s) if c.strip()]
                buf = ""
                for cl in clauses:
                    if buf and len(buf) + len(cl) > max_chars:
                        parts.append(buf)
                        buf = cl
                    else:
                        buf += cl
                if buf:
                    parts.append(buf)
            else:
                parts.append(s)
    return parts


_VARIATION_SEQ = 0


def local_generate(topic: str, audience: str = "", tone: str = "专业、自然、有感染力",
                   duration: int = 30, extra: str = "", scene: str = "",
                   variation: int | None = None,
                   asset_hints: list[str] | None = None) -> str:
    """本地规则引擎：基于场景蒸馏模板、实拍素材视觉线索与动态轮换种子生成口播脚本（每次重生成自动换钩子与角度）。"""
    global _VARIATION_SEQ
    from .presets import get_preset

    if variation is None:
        v_idx = _VARIATION_SEQ
        _VARIATION_SEQ += 1
    else:
        v_idx = int(variation)

    t = (topic or "视频创作").strip()
    aud = (audience or "观众").strip()
    sec = max(10, int(duration or 30))
    preset = get_preset(scene)

    if preset and preset.local_hooks and preset.local_bodies and preset.local_closings:
        avg_shot = sum(preset.shot_sec_range) / 2.0
        sentence_count = max(4, min(14, round(sec / max(1.8, avg_shot))))
        hooks = [h.format(t=t, aud=aud, sec=sec) for h in preset.local_hooks]
        bodies = [b.format(t=t, aud=aud, sec=sec) for b in preset.local_bodies]
        closings = [c.format(t=t, aud=aud, sec=sec) for c in preset.local_closings]
    else:
        sentence_count = max(4, min(12, round(sec / 4.2)))
        hooks = [
            f"你有没有想过，{t}其实比想象中简单得多？",
            f"今天用{sec}秒，带你彻底看懂{t}。",
            f"关于{t}，大部分人都忽略了一个关键点。",
            f"如果你正在关注{t}，这条视频一定要看完。",
        ]
        bodies = [
            f"第一，{t}的核心在于把复杂的事情拆成清晰的步骤。",
            "第二，选对方法和工具，能让你事半功倍，避免走弯路。",
            "第三，持续优化细节，把每个环节做到位，效果自然显现。",
            "第四，结合真实场景去实践，知识才会真正变成你的能力。",
            "在实际应用中，我们建议先明确目标，再逐步推进，最后复盘迭代。",
            f"对{aud}来说，最重要的是先行动起来，在过程中不断调整。",
        ]
        closings = [
            f"如果你觉得有用，记得点赞收藏，关注我，下期继续分享更多关于{t}的干货。",
            "以上就是今天的分享，欢迎在评论区聊聊你的想法，我们下期见。",
            f"关注我，带你用更简单的方式掌握{t}。",
        ]

    # 融合已上传素材的真实画面线索（如房间名/视觉描述），使离线文案也能贴合画面声画同步
    clean_hints = [str(h).strip() for h in (asset_hints or []) if str(h).strip()]
    grounded_bodies: list[str] = []
    for h in clean_hints[:4]:
        h_short = re.sub(r"（.*?）|\(.*?\)", "", h).strip()[:18]
        if h_short:
            grounded_bodies.append(f"看这处{h_short}，实拍细节和整体质感一眼就能感受到。")

    lines = [hooks[(sentence_count + v_idx) % len(hooks)]]
    body_n = max(1, sentence_count - 2)
    merged_pool = grounded_bodies + [bodies[(i + v_idx) % len(bodies)] for i in range(len(bodies))]
    for i in range(body_n):
        lines.append(merged_pool[i % len(merged_pool)])
    lines.append(closings[(sentence_count + v_idx) % len(closings)])
    if extra.strip():
        lines.insert(1, extra.strip())
    if not preset and tone and "轻松" in tone and v_idx % 2 == 0:
        lines[0] = f"嘿，今天聊聊{t}，真的没你想的那么难！"
    return "\n".join(lines)


def llm_generate(topic: str, audience: str = "", tone: str = "专业、自然、有感染力",
                 duration: int = 30, extra: str = "", override: dict | None = None,
                 scene: str = "", asset_hints: list[str] | None = None) -> str | None:
    """通过统一 LLM 接入层（多厂商/本地 Ollama）生成口播文案；未配置返回 None。"""
    from . import providers
    from .presets import get_preset
    if not providers.is_llm_ready(override):
        return None
    preset = get_preset(scene)
    scene_block = (
        f"\n{preset.director_rules}\n每行严格控制在 {preset.max_chars} 字以内，确保镜头切换节奏紧凑。\n"
        if preset else ""
    )
    hints_block = ""
    clean_hints = [str(h).strip() for h in (asset_hints or []) if str(h).strip()][:8]
    if clean_hints:
        hints_block = "当前已上传实拍素材画面内容：\n" + "\n".join(f"- {h}" for h in clean_hints) + "\n请让口播文案紧扣这些真实画面。\n"
    prompt = (
        f"请为以下主题写一段短视频口播文案：\n"
        f"主题：{topic}\n目标受众：{audience or '大众'}\n风格：{tone}\n"
        f"目标时长：约{duration}秒（中文语速约每秒4~5字，约{duration * 4}字）\n"
        + (f"补充要求：{extra}\n" if extra else "")
        + hints_block
        + scene_block
        + "要求：每句独立成行，句子简短口语化，前1.3秒直接出强钩子，有核心内容与结尾互动引导，不要序号、标题和任何标记。"
    )
    try:
        text = providers.chat(
            [{"role": "system", "content": "你是专业短视频口播文案编剧，只输出文案正文。"},
             {"role": "user", "content": prompt}],
            override=override, temperature=0.85, max_tokens=1500,
        )
        text = providers.strip_markdown(text)
        return text or None
    except Exception:
        return None


def _parse_numbered_lines(text: str, n: int) -> list[str] | None:
    """解析模型返回的逐行文案：去掉 1. / - / ① 等前缀，要求恰好 n 行。"""
    from . import providers
    raw = providers.strip_markdown(text)
    lines: list[str] = []
    for ln in raw.splitlines():
        ln = ln.strip()
        if not ln:
            continue
        ln = re.sub(r"^(?:第\s*\d+\s*[行句镜]?\s*[:：.、）)]?|\d+\s*[.、)）:：]|[①-⑳]|[-*•])\s*", "", ln).strip()
        if ln:
            lines.append(ln)
    if len(lines) != n:
        return None
    # 清理模型偶发的重复标点（如 "。，"）
    return [re.sub(r"[。！？]+[，,]", "，", re.sub(r"[，,]+[。！？]", "。", l)) for l in lines]


def llm_rewrite_property(info: dict, base_lines: list[str], override: dict | None = None) -> list[str] | None:
    """用大模型把房产口播改写得更有吸引力（保留逐句结构，一句一镜）。

    给初稿编号并要求模型按编号逐行输出；行数不对时自动重试（最多 3 次），
    仍失败才返回 None（调用方回退本地模板）。
    """
    from . import providers
    if not providers.is_llm_ready(override):
        return None
    n = len(base_lines)
    numbered = "\n".join(f"{i + 1}. {line}" for i, line in enumerate(base_lines) if line.strip())
    prompt = (
        f"下面是一套房产房源视频的口播初稿，共 {n} 行，每行对应一个镜头（开场 → 各房间 → 结尾报价）。\n"
        f"房源信息：小区 {info.get('community', '')}，户型 {info.get('layout', '')}，"
        f"面积 {info.get('area', '')} 平，总价 {info.get('price', '')} 万，"
        f"卖点：{info.get('highlights', '')}，联系电话 {info.get('phone', '')}。\n"
        f"初稿：\n{numbered}\n\n"
        f"请逐行改写：必须严格输出 {n} 行，每行以“编号. ”开头（1. 到 {n}.），与初稿一一对应、顺序不变；"
        "每行是一句自然口语化的解说，可以更有画面感和吸引力，"
        "但不要编造初稿和房源信息里没有的事实（面积/价格/电话/卖点必须一致）。"
        f"只输出这 {n} 行，不要标题、空行或任何解释。"
    )
    for attempt in range(3):
        try:
            text = providers.chat(
                [{"role": "system", "content": "你是资深房产短视频口播文案编剧，只输出带编号的逐行文案。"},
                 {"role": "user", "content": prompt}],
                override=override, temperature=0.7 if attempt == 0 else 0.4, max_tokens=1200,
            )
            lines = _parse_numbered_lines(text, n)
            if lines:
                return lines
        except Exception:
            continue
    return None


def generate_script(topic: str, audience: str = "", tone: str = "专业、自然、有感染力",
                    duration: int = 30, extra: str = "", source: str = "auto",
                    scene: str = "", asset_hints: list[str] | None = None) -> tuple[str, str]:
    """返回 (文案, 来源 local|llm)。"""
    if source in ("auto", "llm"):
        t = llm_generate(topic, audience, tone, duration, extra, scene=scene, asset_hints=asset_hints)
        if t:
            return t, "llm"
        if source == "llm":
            # 显式要求 llm 但不可用 → 回退本地并标注
            return local_generate(topic, audience, tone, duration, extra, scene=scene, asset_hints=asset_hints), "local(fallback)"
    return local_generate(topic, audience, tone, duration, extra, scene=scene, asset_hints=asset_hints), "local"


def estimate_duration(text: str) -> float:
    """粗略估计口播时长（中文约 4.2 字/秒 + 标点停顿）。"""
    chars = len(re.sub(r"\s", "", text))
    return round(chars / 4.2 + 0.3, 1)
