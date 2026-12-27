"""场景预设库：基于 4 大核心场景 302 个实名创作者样本 + 5 亿级大样本留存统计蒸馏的拍摄/剪辑/脚本参数。"""
from __future__ import annotations

from dataclasses import dataclass, field, asdict


@dataclass(frozen=True)
class ScriptTemplate:
    id: str
    scene: str
    name: str
    tag: str          # 结构标签，如 "第一视角动线" / "PAS痛点爆款"
    duration: int
    desc: str         # 适用说明
    body: str         # 逐行分镜口播模板（支持 {topic} 占位符）

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass(frozen=True)
class ScenePreset:
    id: str
    name: str
    icon: str
    theme_id: str
    duration: int
    max_chars: int                   # 单镜字幕/口播建议最大字数（用于拆句控制单镜时长 ASL）
    shot_sec_range: tuple[float, float]
    transition: str                  # natural | none | fade
    bgm_volume: float                # BGM 相对音量
    voice_rate: str                  # TTS 默认语速
    intro: bool                      # 默认关闭片头卡，确保 0-1.3s 直接出有效画面钩子
    outro: bool
    tone: str                        # 口播风格描述
    effect_cycle: tuple[str, ...]    # 默认轻运镜循环（克制防幻灯片感）
    summary_hint: str                # UI 展示的一句话方法论提示
    director_rules: str              # 注入 LLM 文案与 AI 导演编排的硬性规则
    local_hooks: tuple[str, ...] = field(default_factory=tuple)
    local_bodies: tuple[str, ...] = field(default_factory=tuple)
    local_closings: tuple[str, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict:
        d = asdict(self)
        d["shot_sec_range"] = list(self.shot_sec_range)
        d["effect_cycle"] = list(self.effect_cycle)
        d["templates"] = [t.to_dict() for t in SCRIPT_TEMPLATES if t.scene == self.id]
        return d


SCENE_PRESETS: dict[str, ScenePreset] = {
    "realestate": ScenePreset(
        id="realestate",
        name="房产实景带看",
        icon="🏠",
        theme_id="estate_warm",
        duration=45,
        max_chars=16,
        shot_sec_range=(2.8, 4.5),
        transition="natural",
        bgm_volume=0.12,
        voice_rate="+0%",
        intro=False,
        outro=False,
        tone="沉稳真诚、第一视角实景带看口吻，按入户动线推进，突出采光格局与真实居住体验",
        effect_cycle=("kenburns", "zoom_in"),
        summary_hint="68 样本蒸馏 · 第一视角入户动线 · 单镜 2.8–4.5s · 硬切/微叠化 ≤0.3s · BGM 轻底噪",
        director_rules=(
            "【场景规则：房产实景带看】\n"
            "1. 0–1.3 秒强视觉钩子：第一镜直接放最震撼的采光/景观/客厅主视角，配合面积或体验反差开场，严禁空洞开场白。\n"
            "2. 严格第一视角走动动线：按「入户/玄关 → 客餐厅 → 景观阳台 → 厨房 → 主卧套房 → 卫浴」真实看房顺序编排，严禁出现第三视角旁观口吻。\n"
            "3. 节奏与字幕：单句控制在 16 字以内（约 3–4 秒/镜），保留空间呼吸感，每套房聚焦 3 个核心居住卖点。\n"
            "4. 转场克制：以自然硬切为主（transition 优先用 natural 或 none），禁止花哨 3D 特效，保持真人实拍质感。"
        ),
        local_hooks=(
            "推开门这一刻，{t}的采光和通透感一下就扑过来了。",
            "带你看一套真实的{t}，第一眼最打动人的是这个主视角。",
            "如果你在看{t}，这几个真实居住细节一定要亲自感受下。",
        ),
        local_bodies=(
            "进门先看客餐厅动线，整体开间非常舒展。",
            "正南向大面宽采光，白天几乎不用开灯。",
            "顺着动线往里走，厨房台面和操作距离都很顺手。",
            "主卧套房保留了充足的安静私密感与收纳空间。",
            "走到阳台这边，视野完全没有遮挡，通风也很舒服。",
            "每一处尺度都贴合真实生活，而不是样板间摆拍。",
        ),
        local_closings=(
            "想看{t}完整户型图或预约实地看房，欢迎在评论区留言。",
            "喜欢这套{t}的感觉，记得点赞收藏，下期继续带你实景看房。",
        ),
    ),
    "social": ScenePreset(
        id="social",
        name="抖音/小红书竖屏种草",
        icon="📱",
        theme_id="vertical_vlog",
        duration=28,
        max_chars=11,
        shot_sec_range=(1.5, 2.5),
        transition="none",
        bgm_volume=0.20,
        voice_rate="+10%",
        intro=False,
        outro=False,
        tone="轻快高能、第一人称真实种草，直击痛点、结果前置、短句高频切镜",
        effect_cycle=("none", "zoom_in"),
        summary_hint="78 样本蒸馏 · 21–34s 完播峰值 · 单镜 1.5–2.5s · 1.3s 痛点钩子 · 利落直切",
        director_rules=(
            "【场景规则：抖音/小红书竖屏种草】\n"
            "1. 1.3 秒生死钩子：第一句必须痛点直击或结果前置（Before/After 对比或反常识结论），且必须与正文强相关，防止第 4 秒滑走。\n"
            "2. 高频视觉打断：单句严格控制在 11 字以内（约 1.5–2.5 秒/镜），每 3–5 秒切换一次景别（全景 → 手部特写 → 细节对比）。\n"
            "3. PAS 爆款结构：痛点直击 → 实拍使用/改造过程 → 效果对比与细节证明 → 清单总结/收藏引导。\n"
            "4. 零拖泥带水：全部使用利落硬切（transition 用 none），适合静音刷屏快速阅读。"
        ),
        local_hooks=(
            "别再瞎折腾{t}了，试试这一招。",
            "关于{t}，90%的人第一步就做错了。",
            "用了这个{t}的方法，质感直接翻倍。",
        ),
        local_bodies=(
            "先看改造前的真实痛点，一眼就显杂乱。",
            "关键只改这一个细节，成本超低。",
            "近看材质和光影，高级感马上出来。",
            "前后同机位一对比，差距肉眼可见。",
            "日常用起来顺手省心，完全不踩雷。",
            "小空间照样能抄作业，几分钟就搞定。",
        ),
        local_closings=(
            "需要{t}同款清单，直接点个收藏防走丢。",
            "觉得实用记得点赞关注，下期继续分享好物。",
        ),
    ),
    "tech": ScenePreset(
        id="tech",
        name="产品 / 科技数码评测",
        icon="✨",
        theme_id="tech_dark",
        duration=45,
        max_chars=14,
        shot_sec_range=(2.0, 3.2),
        transition="natural",
        bgm_volume=0.15,
        voice_rate="+5%",
        intro=False,
        outro=False,
        tone="冷静克制、专业实测、高信息密度，结论前置并在中段客观指出优缺点",
        effect_cycle=("zoom_in", "kenburns", "none"),
        summary_hint="76 样本蒸馏 · 结论前置 + 中段客观优缺点 · 单镜 2.0–3.2s · 微距 B-Roll 切镜",
        director_rules=(
            "【场景规则：产品/科技数码开箱评测】\n"
            "1. 0–3 秒结论/悬念前置：第一镜直接给核心判断或最大亮点微距画面，不要冗长寒暄。\n"
            "2. 画面高密度切换：单句控制在 14 字以内（约 2.0–3.2 秒/镜），每个参数或卖点必须对应具体细节画面，绝不单调念参数。\n"
            "3. 中段 45% 反转留存钩子：在视频中后段客观指出 1 个真实使用短板或适用边界，显著提升可信度与完播率。\n"
            "4. 结尾一句话购买建议：清晰说明“适合谁买 / 谁可以再等等”。"
        ),
        local_hooks=(
            "深度体验{t}一周，先说结论：值不值得冲？",
            "{t}到底升级了什么？45秒带你实测看清。",
            "别被参数忽悠，聊聊{t}最真实的上手表现。",
        ),
        local_bodies=(
            "先看做工细节，金属与边缘过渡非常扎实。",
            "上手第一感受是响应极快，日常操作很跟手。",
            "在高频真实场景下实测，稳定性超出预期。",
            "但用久了也发现一个客观短板，得提前说清。",
            "如果你看重效率与体验平衡，这点完全可接受。",
            "相比同价位竞品，它的核心优势集中在细节打磨。",
        ),
        local_closings=(
            "一句话总结：追求省心体验，{t}可以直接入手。",
            "你还想看哪款产品实测？评论区告诉我。",
        ),
    ),
    "vlog": ScenePreset(
        id="vlog",
        name="生活 / 旅行 Vlog",
        icon="🌿",
        theme_id="warm_story",
        duration=45,
        max_chars=15,
        shot_sec_range=(2.2, 3.8),
        transition="natural",
        bgm_volume=0.18,
        voice_rate="-5%",
        intro=False,
        outro=False,
        tone="温暖治愈、第一视角沉浸叙事，有画面呼吸感与情绪余韵，像和朋友轻声聊天",
        effect_cycle=("kenburns", "zoom_out", "zoom_in"),
        summary_hint="80 样本蒸馏 · 五景别叙事 + 呼吸感节奏 · 单镜 2.2–3.8s · 温暖氛围 BGM",
        director_rules=(
            "【场景规则：生活/旅行 Vlog & 第一视角 POV】\n"
            "1. 沉浸式第一视角开场：0–2 秒用最具代入感的“到达/推窗/启程”画面配轻声开场白，建立身临其境感。\n"
            "2. 五景别交替叙事：在远景定空间、中景动作、手部/细节特写与主观 POV 之间自然交替，彻底告别风景照轮播。\n"
            "3. 呼吸感与微故事弧线：单句控制在 15 字以内（约 2.2–3.8 秒/镜），按「出发期待 → 有温度的具体体验 → 一句话情绪余韵」推进。\n"
            "4. 声音与画面融合：自然过渡（transition 用 natural），结尾留下一句有共鸣的金句。"
        ),
        local_hooks=(
            "如果只留一天给{t}，我想把这一刻存进记忆里。",
            "穿过人群走进{t}，慢下来的感觉真的很治愈。",
            "有些地方和瞬间，就像{t}，总能让人重新充满电。",
        ),
        local_bodies=(
            "清晨的光刚落下来，整条街还带着安静的呼吸感。",
            "随手拍下的这些小细节，比打卡地标更有温度。",
            "不用赶行程，就顺着自己的节奏慢慢逛。",
            "遇见的味道和风景，都在提醒生活值得好好感受。",
            "傍晚的风吹过来，所有的疲惫好像一下子都散了。",
            "原来最好的旅行，从来不是去了多远，而是此刻在场。",
        ),
        local_closings=(
            "把这段{t}的温柔送给你，愿你今天也有好心情。",
            "你最想和谁一起去{t}？欢迎在评论区聊聊。",
        ),
    ),
}


SCRIPT_TEMPLATES: tuple[ScriptTemplate, ...] = (
    # ---------------- 场景 1：房产实景带看（4 套） ----------------
    ScriptTemplate(
        id="re_tour",
        scene="realestate",
        name="第一视角动线带看",
        tag="入户→公区→主卧",
        duration=45,
        desc="参照 Enes Yilmazer / 小艾大叔，按真实看房动线推进，严禁第三视角",
        body=(
            "推开门这一刻，{topic}的采光和通透感直接扑过来。\n"
            "进门先看独立玄关，顺手放包换鞋动线非常自然。\n"
            "往里走是横厅客餐厅，整面落地窗把阳光拉满。\n"
            "站到阳台往外看，视野开阔没有遮挡，通风很舒服。\n"
            "转身进厨房，台面和操作动线够宽敞，做饭不拥挤。\n"
            "主卧套房安静私密，衣帽间和卫浴动线一步到位。\n"
            "想看{topic}完整户型图或预约实景带看，评论区告诉我。"
        ),
    ),
    ScriptTemplate(
        id="re_contrast",
        scene="realestate",
        name="面积/价格反差钩子",
        tag="1.3s 强反差开场",
        duration=40,
        desc="前 1.3 秒抛面积/总价/采光反差，聚焦 3 个硬核卖点拉高完播",
        body=(
            "同预算看了一圈，{topic}竟然能做到这么通透的格局。\n"
            "第一个惊喜是南向大面宽，下午三点客厅依然满屋阳光。\n"
            "第二个亮点是公区零浪费，餐厅客厅一体显大二十平。\n"
            "第三个细节是主卧带飘窗和独立卫浴，居住私密感拉满。\n"
            "如果你也在找自住高性价比好房，这套值得实地看一次。\n"
            "需要{topic}底价和户型资料，点个收藏私信我。"
        ),
    ),
    ScriptTemplate(
        id="re_lifestyle",
        scene="realestate",
        name="居住场景沉浸式",
        tag="生活画面代入",
        duration=45,
        desc="参照 The Local Project / Never Too Small，用生活画面替代冰冷参数",
        body=(
            "想象一下，每天清晨被阳光叫醒在{topic}是什么体验。\n"
            "在落地窗边冲一杯咖啡，窗外风景就是最好的背景。\n"
            "开放式客餐厅让做饭和聊天自然连在一起。\n"
            "每个角落都预留了充足收纳，家里常年保持清爽整洁。\n"
            "傍晚拉上窗帘，回到安静的主卧套房彻底放松。\n"
            "好房子不是冰冷的面积数字，而是住进去后的松弛感。\n"
            "喜欢{topic}这种生活氛围，欢迎预约现场感受。"
        ),
    ),
    ScriptTemplate(
        id="re_pitfall",
        scene="realestate",
        name="看房避坑对比型",
        tag="痛点对比转化",
        duration=40,
        desc="先点破同片区常见户型硬伤，再展示本套如何解决，信任感最强",
        body=(
            "买房最怕采光差和过道浪费，看看{topic}是怎么破局的。\n"
            "很多同面积户型餐厅发暗，但这套南北通透全明采光。\n"
            "动静分区清晰，客厅待客完全不会打扰卧室休息。\n"
            "阳台进深足够，既能晾晒也能留出一块休闲茶座。\n"
            "实地看过采光和楼间距，你就能明白为什么它抢手。\n"
            "想对比{topic}同小区在售房源，评论区留个言。"
        ),
    ),

    # ---------------- 场景 2：抖音/小红书竖屏种草（4 套） ----------------
    ScriptTemplate(
        id="sc_pas",
        scene="social",
        name="痛点直击 PAS 爆款",
        tag="28s 完播峰值",
        duration=28,
        desc="前 1.3 秒痛点锁定 + 短句高频硬切（≤11字/镜），适配静音刷屏",
        body=(
            "别再瞎折腾{topic}了！\n"
            "90%的人第一步就踩坑。\n"
            "以前又乱又显廉价。\n"
            "其实只改这一个细节。\n"
            "近看材质质感直接拉满。\n"
            "前后对比差距肉眼可见。\n"
            "几分钟就能抄作业搞定。\n"
            "同款清单先收藏防走丢！"
        ),
    ),
    ScriptTemplate(
        id="sc_before_after",
        scene="social",
        name="前后改造对比卡点",
        tag="Before/After 强反差",
        duration=25,
        desc="适合家居改造、软装、美妆妆前妆后，强多巴胺满足感",
        body=(
            "低成本改造{topic}有多香？\n"
            "先看改造前的真实样子。\n"
            "光影杂乱完全没有氛围。\n"
            "第一步清空多余杂物。\n"
            "第二步换上核心单品。\n"
            "瞬间高级感直接溢出屏幕！\n"
            "小预算照样能抄这份作业。\n"
            "想要清单评论区扣1！"
        ),
    ),
    ScriptTemplate(
        id="sc_list",
        scene="social",
        name="3 个宝藏细节清单",
        tag="清单体高收藏",
        duration=28,
        desc="数字钩子 + 3 镜特写快切，天然拉高收藏率与复看率",
        body=(
            "关于{topic}后悔没早知道！\n"
            "分享3个真香宝藏细节。\n"
            "第一，颜值耐看完全不挑搭。\n"
            "第二，上手顺手省心一半。\n"
            "第三，细节做工远超同价位。\n"
            "用过一次就再也回不去。\n"
            "完整清单已整理好。\n"
            "点赞收藏慢慢看！"
        ),
    ),
    ScriptTemplate(
        id="sc_anti",
        scene="social",
        name="反常识避坑种草",
        tag="逆向钩子高停留",
        duration=26,
        desc="用反常识结论打破惯性滑屏，再给出真实好物替代方案",
        body=(
            "劝你别乱花钱买{topic}！\n"
            "看清这三点再下单不迟。\n"
            "花哨功能其实根本用不上。\n"
            "真正决定体验的是核心材质。\n"
            "实拍近景你看这个细腻度。\n"
            "挑对款省一半预算还耐用。\n"
            "把这篇转给正准备买的朋友！"
        ),
    ),

    # ---------------- 场景 3：产品 / 科技数码评测（3 套） ----------------
    ScriptTemplate(
        id="tc_verdict",
        scene="tech",
        name="结论前置 + 客观优缺点",
        tag="MKBHD / Dave2D 范式",
        duration=45,
        desc="0–3 秒先给结论，45% 处抛出客观短板拉高信任度与完播率",
        body=(
            "深度实测{topic}一周，先说结论：值不值得冲？\n"
            "先看外观工艺，边角过渡和材质质感非常扎实。\n"
            "上手第一感受是响应干脆，核心体验提升明显。\n"
            "在高频真实场景连测，稳定性完全超出预期。\n"
            "但用了七天，我也发现两个必须提前说清的短板。\n"
            "第一是极限负载下仍有妥协，重度用户要注意。\n"
            "如果你追求省心均衡，{topic}依然是目前首选。\n"
            "你还想看哪款实测对比？评论区告诉我。"
        ),
    ),
    ScriptTemplate(
        id="tc_unbox",
        scene="tech",
        name="沉浸开箱第一上手",
        tag="微距 B-Roll + 触感",
        duration=38,
        desc="参照 Unbox Therapy，突出开箱仪式感、微距工艺与最炸裂亮点",
        body=(
            "今天开箱{topic}，看看真机到底有多惊艳。\n"
            "拆开包装第一眼，极简设计语言很有辨识度。\n"
            "拿在手里重量分布均衡，按键阻尼非常清脆。\n"
            "最让我意外的，是这个核心功能的实际表现。\n"
            "一镜到底实测下来，几乎没有明显短板。\n"
            "一句话总结：冲着质感与效率，{topic}很能打。\n"
            "关注我，下期带来深度长期体验报告。"
        ),
    ),
    ScriptTemplate(
        id="tc_vs",
        scene="tech",
        name="真实场景横评对比",
        tag="不念参数看实测",
        duration=42,
        desc="避开枯燥参数表，直接用真实日常场景对比拉开差距",
        body=(
            "别只看参数表，真实场景下{topic}到底强在哪？\n"
            "场景一日常轻度使用，流畅度和细节控制都很稳。\n"
            "场景二高压连续输出，差距一下子就拉开了。\n"
            "细节体验的打磨，才是每天都能感知到的加分项。\n"
            "预算充足直接冲主力款，追求实用选基础版就够。\n"
            "觉得这份实测帮到你，记得点赞收藏。"
        ),
    ),

    # ---------------- 场景 4：生活 / 旅行 Vlog（3 套） ----------------
    ScriptTemplate(
        id="vl_48h",
        scene="vlog",
        name="城市漫步 48h POV",
        tag="五景别沉浸叙事",
        duration=45,
        desc="第一视角推窗/启程开场，远中近特写交替，告别风景照轮播",
        body=(
            "如果只留一天给{topic}，我想把这一刻存进记忆里。\n"
            "清晨的第一束光落下来，整条街还带着安静的呼吸。\n"
            "顺着小巷慢慢走，随手拍下的细节比地标更有温度。\n"
            "钻进一家本地小店，热气腾腾的烟火气最治愈人心。\n"
            "傍晚的风吹过天际线，所有的疲惫一下子都散了。\n"
            "原来最好的旅行，从来不是赶路，而是此刻在场。\n"
            "你最想和谁一起去{topic}？评论区聊聊。"
        ),
    ),
    ScriptTemplate(
        id="vl_heal",
        scene="vlog",
        name="慢生活治愈系独白",
        tag="情绪金句 + 呼吸感",
        duration=40,
        desc="参照房琪 / Nathaniel Drew，慢语速、强氛围感与情绪余韵",
        body=(
            "生活太快的时候，就来{topic}给自己放个小假。\n"
            "不看攻略不赶时间，只跟着光线和心情走。\n"
            "风吹过树叶的声音，和手边一杯温热的咖啡。\n"
            "慢下来才发现，平凡日子里藏着这么多温柔细节。\n"
            "不必急着奔向远方，眼前的这一刻就足够美好。\n"
            "把这段{topic}的松弛感送给你，愿你今天有好心情。"
        ),
    ),
    ScriptTemplate(
        id="vl_story",
        scene="vlog",
        name="微故事三幕弧线",
        tag="出发→惊喜→余韵",
        duration=42,
        desc="参照 Casey Neistat，60 秒内完成“期待→意外发现→收获”完整弧线",
        body=(
            "原本只是随手路过{topic}，没想到成了今年最难忘的一天。\n"
            "刚出发时还担心天气不给力，差点直接放弃。\n"
            "但转过这个街角，眼前的画面瞬间值回所有期待。\n"
            "和当地人聊了几句，还解锁了地图上搜不到的宝藏角落。\n"
            "很多惊喜，都是在走出计划的那一刻才发生的。\n"
            "关注我，下期继续带你第一视角探索更多宝藏地。"
        ),
    ),
)


def get_preset(scene: str | None) -> ScenePreset | None:
    if not scene:
        return None
    return SCENE_PRESETS.get(str(scene).strip().lower())


def list_presets() -> list[dict]:
    return [p.to_dict() for p in SCENE_PRESETS.values()]


def list_templates(scene: str | None = None) -> list[dict]:
    sc = (scene or "").strip().lower()
    items = [t for t in SCRIPT_TEMPLATES if not sc or t.scene == sc]
    return [t.to_dict() for t in items]

