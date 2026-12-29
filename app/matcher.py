"""分镜匹配引擎：按文案关键词/语义自动为句子匹配素材，并自动选入点。"""
from __future__ import annotations

import re
from collections import defaultdict

import jieba

# 关键词 → 标签/场景语义词表（覆盖科技产品、房产带看、抖音种草、生活旅行四大高频场景，无需外部嵌入模型）
SEMANTIC_LEXICON: dict[str, list[str]] = {
    "科技": ["科技", "技术", "ai", "人工智能", "智能", "代码", "软件", "算法", "系统", "平台", "数字", "云", "芯片", "机器", "自动", "模型", "大模型", "性能", "算力", "屏幕"],
    "产品": ["产品", "功能", "设备", "手机", "电脑", "工具", "应用", "界面", "体验", "发布", "新品", "设计", "外观", "质感", "好物", "开箱", "配置"],
    "城市": ["城市", "街道", "楼宇", "园区", "公司", "办公室", "通勤", "商业", "地标", "天际线", "夜景", "商圈", "配套", "地铁"],
    "风景": ["自然", "风景", "山", "海", "天空", "蓝天", "绿意", "日落", "光", "清晨", "森林", "旅行", "户外", "春天", "季节", "公园", "绿化", "视野"],
    "户外": ["户外", "露营", "徒步", "漫步", "街拍", "阳光", "草坪", "花园", "院子", "外立面", "小区"],
    "人物": ["人", "用户", "团队", "员工", "朋友", "家人", "我们", "大家", "主播", "嘉宾", "出镜", "自拍", "模特", "穿搭"],
    "办公": ["会议", "办公", "工作", "方案", "汇报", "白板", "讨论", "协作", "效率", "职场", "书房", "工位"],
    "美食": ["美食", "食物", "吃", "咖啡", "茶", "餐厅", "味道", "新鲜", "下午茶", "探店", "色泽", "料理"],
    "室内": ["室内", "房间", "家", "客厅", "桌面", "生活", "空间", "温馨", "采光", "通透", "装修", "家具", "软装"],
    "房产": ["房产", "房子", "房源", "户型", "带看", "买房", "南北通透", "得房率", "总价", "首付", "物业", "楼盘", "实景", "平层"],
    "客厅": ["客厅", "横厅", "沙发", "电视墙", "会客", "落地窗", "开间"],
    "卧室": ["卧室", "主卧", "次卧", "大床", "飘窗", "衣帽间", "套房", "睡眠"],
    "厨房": ["厨房", "餐厨", "岛台", "橱柜", "做饭", "烟火气", "明厨"],
    "阳台": ["阳台", "露台", "观景", "晾晒", "南向"],
    "卫生间": ["卫生间", "卫浴", "干湿分离", "浴室", "明卫"],
    "演示": ["演示", "展示", "操作", "步骤", "教程", "示例", "录屏", "效果", "画面", "实测"],
    "特写": ["细节", "特写", "质感", "微距", "关键", "核心", "重点", "近景", "做工"],
}

STOPWORDS = set("的 了 和 是 在 我 你 他 她 它 们 这 那 有 就 都 也 很 到 说 要 去 会 着 看 好 自己 我们 你们 他们 大家 一个 一些 如果 因为 所以 但是 然后 可以 这个 那个 什么 怎么 为什么 以及 还是 或者 就是 其实 非常 真的 已经 可能 需要 进行 通过 对于 关于 一下 一起 起来 出来 时候 现在 今天".split())


def _tokens(text: str) -> list[str]:
    text_l = text.lower()
    words = []
    for w in jieba.cut(text_l):
        w = w.strip()
        if len(w) < 2:
            continue
        if w in STOPWORDS:
            continue
        if re.fullmatch(r"[\W_]+", w):
            continue
        words.append(w)
    # 去重保序
    seen = set()
    out = []
    for w in words:
        if w not in seen:
            seen.add(w)
            out.append(w)
    return out


def _expand_semantic(words: list[str]) -> set[str]:
    """把文案词扩展到语义标签集合。"""
    tags: set[str] = set()
    joined = " ".join(words)
    for tag, kws in SEMANTIC_LEXICON.items():
        if any(k in joined for k in kws):
            tags.add(tag)
    return tags


def score_asset(seg_words: list[str], seg_semantic: set[str], asset, raw_text: str = "") -> tuple[float, str]:
    """计算句子与素材（含文件名、自动标签、AI/本地视觉描述 caption 及房间属性）的相关度得分及理由。"""
    score = 0.0
    reasons: list[str] = []
    asset_name = (getattr(asset, "name", "") or "").lower()
    asset_caption = (getattr(asset, "caption", "") or "").lower()
    asset_room = (getattr(asset, "room", "") or "").strip()
    asset_tags = set(getattr(asset, "tags", None) or [])
    if asset_room:
        asset_tags.add(asset_room)

    # 0) 空间/房间精确匹配（房产与室内带看强约束）
    if asset_room and (asset_room in raw_text or asset_room in seg_semantic):
        score += 2.8
        reasons.append(f"空间匹配:{asset_room}")

    # 1) 名称直接命中
    name_hit = [w for w in seg_words if w in asset_name]
    if name_hit:
        score += 1.5 * len(name_hit)
        reasons.append(f"名称命中:{','.join(name_hit[:3])}")

    # 2) 视觉画面描述（caption）直接命中与语义扩展命中（解决 IMG_xxxx 等无意义文件名匹配）
    cap_words = _tokens(asset_caption) if asset_caption else []
    cap_semantic = _expand_semantic(cap_words) if cap_words else set()
    if asset_caption:
        cap_hit = [w for w in seg_words if w in asset_caption]
        if cap_hit:
            score += 1.6 * len(cap_hit)
            reasons.append(f"画面命中:{','.join(cap_hit[:3])}")

    # 3) 语义标签命中（合并 asset.tags 与视觉描述推导出的语义簇）
    combined_tags = asset_tags | cap_semantic
    tag_hit = seg_semantic & combined_tags
    if tag_hit:
        score += 2.0 * len(tag_hit)
        reasons.append(f"语义匹配:{','.join(sorted(tag_hit)[:3])}")

    # 4) 素材文件名/描述分词与文案词重叠
    asset_words = set(_tokens(asset_name)) | set(cap_words)
    overlap = asset_words & set(seg_words)
    if overlap:
        score += 1.0 * len(overlap)
        reasons.append(f"关键词重叠:{','.join(list(overlap)[:3])}")

    # 5) 优先级：视频>图片>音频；有画面优先
    if asset.kind == "video":
        score += 0.4
    elif asset.kind == "image":
        score += 0.2
    else:
        score -= 2.0  # 音频不参与画面分镜

    # 6) 画质/时长加分
    q = (getattr(asset, "analysis", None) or {}).get("quality", {}).get("score", 0.5)
    score += q * 0.3
    if asset.kind == "video" and 3 <= getattr(asset, "duration", 0) <= 15:
        score += 0.15
    return score, "; ".join(reasons) if reasons else "通用填充"


def pick_segment_start(asset, need_dur: float, used_ranges: list[tuple[float, float]]) -> tuple[float, str]:
    """为素材选择入点：优先用粗剪分析的高光片段，避开已用区间。"""
    if asset.kind != "video" or asset.duration <= 0:
        return 0.0, "静帧/短素材"
    if asset.duration <= need_dur + 0.2:
        return 0.0, "素材时长刚好"

    highlights = (asset.analysis or {}).get("highlights") or []
    # 高光片段按分数排序，找时长足够且未用的
    for h in highlights:
        s, e = float(h["start"]), float(h["end"])
        if e - s >= need_dur:
            # 避开已用区间
            candidate = s
            overlap = any(not (candidate + need_dur <= us or candidate >= ue) for us, ue in used_ranges)
            if not overlap:
                return round(candidate, 2), f"高光片段(score={h['score']})"
            # 尝试后移
            for us, ue in sorted(used_ranges):
                if candidate < ue and candidate + need_dur > us:
                    candidate = ue
            if candidate + need_dur <= asset.duration:
                return round(candidate, 2), "高光片段(顺延)"
    # 兜底：避开已用区间与片头黑场，避免同一长视频连续镜头重复播放同一画面
    base_start = min(max(0.0, asset.duration * 0.05), max(0.0, asset.duration - need_dur - 0.1))
    candidate = base_start
    if used_ranges:
        for us, ue in sorted(used_ranges):
            if candidate < ue + 0.5 and candidate + need_dur > us:
                candidate = ue + 0.5
        if candidate + need_dur > asset.duration:
            # 若后半段空间不足，在总时长内按已用次数均匀错开起点
            span = max(0.0, asset.duration - need_dur)
            candidate = (span * ((len(used_ranges) % 4) + 1) / 5.0) if span > 0 else 0.0
    candidate = max(0.0, min(candidate, max(0.0, asset.duration - need_dur)))
    return round(candidate, 2), ("顺延入点" if used_ranges else "默认入点")


def match_segments(segments: list[dict], assets: list) -> list[dict]:
    """为每个分镜匹配素材。

    segments: [{id, text, duration, ...}]
    返回补充 asset_id/asset_start/match_reason 的分镜列表。
    """
    visual = [a for a in assets if a.kind in ("video", "image")]
    usage_count: dict[str, int] = defaultdict(int)
    used_ranges: dict[str, list[tuple[float, float]]] = defaultdict(list)

    for seg in segments:
        text = seg.get("text", "")
        need = float(seg.get("duration") or 3.0)
        words = _tokens(text)
        sem = _expand_semantic(words)

        best = None
        best_score = -1e9
        best_reason = ""
        for a in visual:
            # 跳过太短的视频（不足 1 秒无法覆盖）
            if a.kind == "video" and a.duration < min(1.0, need * 0.5):
                continue
            sc, reason = score_asset(words, sem, a, raw_text=text)
            # 已用过多次的素材降权，避免重复
            sc -= usage_count[a.id] * 0.9
            # 同名素材、图片降权（优先视频）
            if a.kind == "image":
                sc -= 0.1
            if sc > best_score:
                best_score, best = sc, a
                best_reason = reason
        if best is None and visual:
            best = visual[0]
            best_reason = "兜底素材"
        if best is None:
            seg["asset_id"] = None
            seg["asset_start"] = 0.0
            seg["match_reason"] = "无可视素材（将使用纯色背景）"
            continue

        start, start_reason = pick_segment_start(best, need, used_ranges[best.id])
        used_ranges[best.id].append((start, start + need))
        usage_count[best.id] += 1
        seg["asset_id"] = best.id
        seg["asset_start"] = start
        seg["match_reason"] = f"{best_reason}; {start_reason}"
        seg["keywords"] = words[:6]
        if not seg.get("effect"):
            sug_eff = ((getattr(best, "vision_meta", None) or {}).get("suggested_effect") or "").strip()
            if sug_eff in ("zoom_in", "zoom_out", "kenburns", "none"):
                seg["effect"] = sug_eff
    return segments
