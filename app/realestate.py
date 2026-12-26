"""房产房源视频：根据房源信息 + 照片/视频 自动生成口播脚本与分镜。"""
from __future__ import annotations

import re

ROOM_RULES: list[tuple[str, list[str]]] = [
    ("户型图", ["户型图", "户型", "平面图", "floorplan", "plan"]),
    ("小区外观", ["小区外观", "外观", "外景", "楼栋", "大门", "小区", "社区", "building", "exterior"]),
    ("客厅", ["客厅", "起居", "会客", "living"]),
    ("餐厅", ["餐厅", "饭厅", "dining"]),
    ("厨房", ["厨房", "kitchen"]),
    ("卧室", ["主卧", "次卧", "卧室", "bedroom"]),
    ("卫生间", ["卫生间", "卫浴", "浴室", "洗手间", "bath"]),
    ("阳台", ["阳台", "露台", "balcony"]),
    ("书房", ["书房", "study"]),
    ("玄关", ["玄关", "入户", "entrance"]),
    ("车位", ["车位", "车库", "停车", "garage", "parking"]),
]

ROOM_PHRASES: dict[str, list[str]] = {
    "客厅": ["客厅宽敞明亮，采光通透", "客厅大气方正，会客很有面子"],
    "餐厅": ["餐厅与客厅相连，空间通透连贯"],
    "厨房": ["厨房动线合理，操作起来很顺手"],
    "卧室": ["卧室安静私密，空间方正好利用", "主卧采光好，休息更舒适"],
    "卫生间": ["卫生间干湿分离，干净整洁"],
    "阳台": ["阳台视野开阔，晾晒休闲两不误"],
    "书房": ["书房独立安静，办公学习都合适"],
    "户型图": ["户型方正，动静分区，空间利用率高"],
    "小区外观": ["小区环境整洁，居住氛围好", "小区配套成熟，出入方便"],
    "玄关": ["入户玄关设计合理，收纳实用"],
    "车位": ["车位方便，停车不愁"],
}

GENERIC_PHRASES = ["实景拍摄，所见即所得", "房屋保养好，拎包即可入住", "位置安静，居住舒适"]


def detect_room(name: str | None) -> str | None:
    low = (name or "").lower()
    for room, kws in ROOM_RULES:
        if any(k.lower() in low for k in kws):
            return room
    return None


def asset_room(asset) -> str | None:
    """优先用手动/自动标注的 room 字段，其次按文件名识别。"""
    return getattr(asset, "room", None) or detect_room(getattr(asset, "name", ""))


def split_points(text: str | None) -> list[str]:
    if not text:
        return []
    parts = re.split(r"[,，、;；\n]+", text)
    return [p.strip() for p in parts if p.strip()]


def _norm_area(area: str) -> str:
    area = (area or "").strip()
    if not area:
        return ""
    if re.search(r"[平㎡平方]", area):
        return area
    return f"{area}平米"


def _norm_price(price: str) -> str:
    price = (price or "").strip()
    if not price:
        return ""
    if re.search(r"[万wW元]", price):
        return price
    return f"{price}万"


def build_property_script(info: dict, assets: list) -> list[dict]:
    """返回 [{asset_id, text, title}]，每个可视素材对应一句口播。"""
    visual = [a for a in assets if getattr(a, "kind", "") in ("video", "image")]
    if not visual:
        return []

    community = (info.get("community") or "").strip()
    if not community:
        raise ValueError("请填写小区 / 楼盘名")
    layout = (info.get("layout") or "").strip()
    area = _norm_area(info.get("area") or "")
    price = _norm_price(info.get("price") or "")
    phone = (info.get("phone") or "").strip()
    points = split_points(info.get("highlights") or "")
    pool = list(points)

    def take_point() -> str | None:
        return pool.pop(0) if pool else None

    def middle_text(asset, idx: int) -> str:
        room = asset_room(asset)
        point = take_point()
        if room:
            phrases = ROOM_PHRASES.get(room) or [f"{room}实景展示"]
            base = phrases[idx % len(phrases)]
            return f"{base}，{point}。" if point else f"{base}。"
        if point:
            return f"{point}。"
        return GENERIC_PHRASES[idx % len(GENERIC_PHRASES)] + "。"

    # 开场
    intro_parts = []
    if community:
        intro_parts.append(community)
    if layout:
        intro_parts.append(layout)
    if area:
        intro_parts.append(f"建筑面积{area}")
    intro = ("，".join(intro_parts) + "，今天带你实景看房。") if intro_parts else "今天带你实景看房。"

    # 结尾
    outro = ""
    if price:
        outro += f"总价{price}，"
    outro += f"看房请联系{phone}，欢迎预约。" if phone else "看房请私信，欢迎预约。"

    title_base = community or "房源实景"
    segments: list[dict] = []
    n = len(visual)

    if n == 1:
        a0 = visual[0]
        room = asset_room(a0)
        point = take_point()
        if room:
            base = (ROOM_PHRASES.get(room) or [f"{room}实景展示"])[0]
            mid = f"{base}，{point}。" if point else f"{base}。"
        elif point:
            mid = f"{point}。"
        else:
            mid = ""
        segments.append({"asset_id": a0.id, "text": f"{intro}{mid}{outro}", "title": title_base})
        return segments

    for i, a in enumerate(visual):
        if i == 0:
            text = intro + middle_text(a, i)
            title = title_base
        elif i == n - 1:
            text = middle_text(a, i) + outro
            title = asset_room(a) or "实景展示"
        else:
            text = middle_text(a, i)
            title = asset_room(a) or "实景展示"
        segments.append({"asset_id": a.id, "text": text, "title": title})
    return segments
