"""数据模型：素材、分镜、口播、模板、项目。"""
from __future__ import annotations

from typing import Literal, Optional
from pydantic import BaseModel, Field


class Asset(BaseModel):
    id: str
    name: str
    kind: Literal["video", "image", "audio"]
    path: str                      # 相对项目目录的路径
    thumb: Optional[str] = None    # 相对项目目录的缩略图路径
    duration: float = 0.0          # 视频/音频时长；图片为 0
    width: int = 0
    height: int = 0
    fps: float = 0.0
    has_audio: bool = False
    size: int = 0
    tags: list[str] = Field(default_factory=list)       # 自动标签（场景/亮度/色调/关键词）
    room: Optional[str] = None                          # 房间标注（客厅/餐厅/厨房/卧室…，可手动改）
    caption: str = ""                                   # 视觉 API 识别出的画面内容描述
    vision_meta: dict = Field(default_factory=dict)     # 视觉识别结构化信息（主体/氛围/建议运镜）
    analysis: dict = Field(default_factory=dict)        # 粗剪分析：场景切点、静音段、高光片段、评分
    created_at: float = 0.0


class ScriptSegment(BaseModel):
    """一句口播文案对应的一个分镜。"""
    id: str
    text: str                                  # 该句文案
    audio_path: Optional[str] = None           # 相对项目的配音文件
    audio_duration: float = 0.0
    audio_voice: str = ""                      # 生成该配音时使用的音色（换音色时据此重新合成）
    audio_rate: str = ""                       # 生成该配音时使用的语速
    subtitle_chunks: list[dict] = Field(default_factory=list)  # [{text,start,end}] 相对本段
    asset_id: Optional[str] = None             # 匹配到的素材
    asset_start: float = 0.0                   # 素材入点（秒）
    duration: float = 0.0                      # 本镜时长（秒），默认=口播时长+留白
    target_duration: float = 0.0               # 显式目标时长（0~300s，0 表示跟随配音时长）
    transition: str = "fade"                   # 转场: fade | fadeblack | slideleft | circleopen | wipeleft | none
    effect: str = "none"                       # 画面效果: none | zoom_in | zoom_out | kenburns
    title: str = ""                            # 屏幕标题（可选）
    keywords: list[str] = Field(default_factory=list)
    match_reason: str = ""
    avatar: bool = True                        # 本镜是否显示数字人小窗


class ThemeConfig(BaseModel):
    """模板主题配置。"""
    id: str
    name: str
    desc: str = ""
    aspect: str = "16:9"              # 16:9 | 9:16 | 1:1
    width: int = 1280
    height: int = 720
    bg: str = "#0E1626"               # 画布底色
    accent: str = "#2F7BFF"           # 强调色
    text_color: str = "#FFFFFF"
    sub_color: str = "#FFFFFF"
    sub_bg: str = "#000000B0"         # 字幕底条
    sub_size: int = 46
    sub_position: str = "bottom"      # bottom | middle | top
    title_style: str = "bar"          # bar | card | minimal | none
    title_size: int = 54
    transition: str = "fade"
    intro: bool = True                # 片头卡
    outro: bool = True                # 片尾卡
    intro_title: str = ""
    intro_sub: str = ""               # 片头副标题（如户型/面积/价格）
    intro_badge: str = ""             # 片头角标（如“实景看房”）
    outro_text: str = ""
    outro_cta: str = ""               # 片尾按钮/联系方式
    show_progress: bool = True        # 进度条
    show_avatar: bool = True
    avatar_size: float = 0.32         # 小窗模式下占画面高度比例
    avatar_position: str = "right-bottom"
    avatar_fullscreen: bool = False
    watermark: str = ""
    bgm: Optional[str] = None         # 相对项目路径
    bgm_volume: float = 0.15
    voice_volume: float = 1.0
    fade_in: float = 0.4
    fade_out: float = 0.6


class Project(BaseModel):
    id: str
    name: str
    created_at: float
    updated_at: float
    assets: list[Asset] = Field(default_factory=list)
    topic: str = ""
    script: str = ""                         # 原始文案（多句换行分隔）
    segments: list[ScriptSegment] = Field(default_factory=list)
    voice: str = "zh-CN-XiaoxiaoNeural"
    voice_rate: str = "+0%"
    theme_id: str = "tech_dark"
    theme: Optional[dict] = None             # 仅覆盖默认主题的用户自定义字段（主题预设字段不复制）
    ai_script_source: str = "local"          # local | llm
    avatar: dict = Field(default_factory=dict)
    settings: dict = Field(default_factory=dict)
    output: Optional[str] = None             # 最终成片相对路径
    output_duration: float = 0.0
    output_srt: str = ""                     # 已提交成片对应的独立 SRT 字幕快照（编辑草稿不覆盖）
    version: int = 0


class GenerateScriptRequest(BaseModel):
    topic: str
    audience: str = ""
    tone: str = "专业、自然、有感染力"
    duration: int = 30
    extra: str = ""
    source: str = "auto"   # auto | local | llm
    scene: str = ""        # realestate | social | tech | vlog | ""


class UpdateProjectRequest(BaseModel):
    name: Optional[str] = None
    topic: Optional[str] = None
    script: Optional[str] = None
    voice: Optional[str] = None
    voice_rate: Optional[str] = None
    theme_id: Optional[str] = None
    theme: Optional[dict] = None
    segments: Optional[list[dict]] = None
    avatar: Optional[dict] = None
    settings: Optional[dict] = None


class RenderRequest(BaseModel):
    quality: str = "standard"      # fast | standard | high
    mode: str = "full"             # full | preview  (preview 半分辨率预览)
    auto_tts: bool = True          # 缺少配音的分镜自动合成
    force_tts: bool = False        # 强制重新合成全部配音
