"""模板系统：主题预设（画幅/配色/字幕/标题/片头片尾/进度条/数字人位置）。"""
from __future__ import annotations

from .models import ThemeConfig

THRESHOLDS = {
    "16:9": (1280, 720),
    "9:16": (720, 1280),
    "1:1": (1080, 1080),
}

THEMES: list[ThemeConfig] = [
    ThemeConfig(
        id="tech_dark", name="科技深蓝", desc="深蓝底色 + 亮蓝强调，适合知识科普/产品介绍",
        aspect="16:9", width=1280, height=720,
        bg="#0E1626", accent="#2F7BFF", text_color="#FFFFFF",
        sub_color="#FFFFFF", sub_bg="#000000B0", sub_size=46, sub_position="bottom",
        title_style="bar", title_size=54, transition="fade",
        intro=True, outro=True, show_progress=True, show_avatar=True,
        avatar_size=0.32, avatar_position="right-bottom", avatar_fullscreen=False,
        watermark="",
    ),
    ThemeConfig(
        id="business_clean", name="商务简约", desc="浅色背景 + 深蓝点缀，适合企业汇报/产品演示",
        aspect="16:9", width=1280, height=720,
        bg="#F5F7FB", accent="#1E5EFF", text_color="#1A2233",
        sub_color="#FFFFFF", sub_bg="#1A2233D0", sub_size=44, sub_position="bottom",
        title_style="card", title_size=52, transition="slideleft",
        intro=True, outro=True, show_progress=True, show_avatar=True,
        avatar_size=0.30, avatar_position="right-bottom", avatar_fullscreen=False,
    ),
    ThemeConfig(
        id="warm_story", name="温暖故事", desc="暖橙色调，适合生活 vlog/情感故事/口播",
        aspect="16:9", width=1280, height=720,
        bg="#1E1512", accent="#FF8A3D", text_color="#FFF6EC",
        sub_color="#FFF6EC", sub_bg="#000000A8", sub_size=46, sub_position="bottom",
        title_style="minimal", title_size=50, transition="fade",
        intro=True, outro=True, show_progress=False, show_avatar=True,
        avatar_size=0.34, avatar_position="left-bottom", avatar_fullscreen=False,
    ),
    ThemeConfig(
        id="vertical_vlog", name="竖屏 Vlog", desc="9:16 竖屏，适合抖音/视频号/小红书",
        aspect="9:16", width=720, height=1280,
        bg="#101418", accent="#FFD166", text_color="#FFFFFF",
        sub_color="#FFFFFF", sub_bg="#000000B0", sub_size=42, sub_position="bottom",
        title_style="bar", title_size=50, transition="fade",
        intro=True, outro=True, show_progress=True, show_avatar=True,
        avatar_size=0.36, avatar_position="right-bottom", avatar_fullscreen=False,
    ),
    ThemeConfig(
        id="square_promo", name="方形宣传", desc="1:1 方图，适合朋友圈/信息流广告",
        aspect="1:1", width=1080, height=1080,
        bg="#0C1B33", accent="#00D4FF", text_color="#FFFFFF",
        sub_color="#FFFFFF", sub_bg="#000000B8", sub_size=44, sub_position="bottom",
        title_style="card", title_size=54, transition="circleopen",
        intro=True, outro=True, show_progress=True, show_avatar=True,
        avatar_size=0.30, avatar_position="right-bottom", avatar_fullscreen=False,
    ),
    ThemeConfig(
        id="estate_warm", name="房产实景", desc="暖金实景风，为房源视频调校：标题条 + 底部字幕 + 数字人顾问",
        aspect="16:9", width=1280, height=720,
        bg="#1A1612", accent="#D8A24A", text_color="#FFF8EC",
        sub_color="#FFFFFF", sub_bg="#000000B4", sub_size=44, sub_position="bottom",
        title_style="bar", title_size=50, transition="fade",
        intro=True, outro=True, show_progress=True, show_avatar=True,
        avatar_size=0.30, avatar_position="right-bottom", avatar_fullscreen=False,
        intro_sub="实景看房", intro_badge="房源实景", outro_cta="欢迎预约看房",
    ),
    ThemeConfig(
        id="estate_vertical", name="房产竖屏", desc="9:16 竖屏房源视频，适合抖音/视频号/小红书带看",
        aspect="9:16", width=720, height=1280,
        bg="#161310", accent="#E0A94F", text_color="#FFF8EC",
        sub_color="#FFFFFF", sub_bg="#000000B8", sub_size=40, sub_position="bottom",
        title_style="bar", title_size=46, transition="fade",
        intro=True, outro=True, show_progress=True, show_avatar=True,
        avatar_size=0.24, avatar_position="right-bottom", avatar_fullscreen=False,
        intro_sub="实景看房", intro_badge="房源实景", outro_cta="欢迎预约看房",
    ),
]

THEME_MAP = {t.id: t for t in THEMES}

# 允许用户覆盖的字段（主题预设的视觉基调字段如 bg/accent 不在此列，切主题时随预设变化）
OVERRIDE_FIELDS = {
    "intro", "outro", "intro_title", "intro_sub", "intro_badge", "outro_text", "outro_cta",
    "watermark", "bgm", "bgm_volume",
    "show_progress", "show_avatar", "avatar_size", "avatar_position", "avatar_fullscreen",
    "aspect", "width", "height", "transition", "sub_position", "title_style",
    "sub_size", "fade_in", "fade_out", "voice_volume",
}
# 切换主题时清空的视觉字段（保留文案/音乐/数字人开关等用户内容）
VISUAL_OVERRIDE_FIELDS = {
    "aspect", "width", "height", "transition", "sub_position", "title_style", "sub_size",
    "fade_in", "fade_out", "voice_volume", "show_progress", "avatar_size",
    "avatar_position", "avatar_fullscreen",
}


def clean_override(override: dict | None) -> dict:
    if not override:
        return {}
    return {k: v for k, v in override.items() if k in OVERRIDE_FIELDS and v is not None}


def reset_visual_override(override: dict | None) -> dict:
    cur = clean_override(override)
    return {k: v for k, v in cur.items() if k not in VISUAL_OVERRIDE_FIELDS}


def get_theme(theme_id: str, override: dict | None = None) -> ThemeConfig:
    base = THEME_MAP.get(theme_id, THEMES[0]).model_copy(deep=True)
    for k, v in clean_override(override).items():
        if k in ThemeConfig.model_fields and v is not None:
            setattr(base, k, v)
    return base


def list_themes() -> list[dict]:
    return [t.model_dump() for t in THEMES]
