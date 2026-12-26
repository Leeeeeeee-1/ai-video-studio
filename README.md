# AI 视频生成器

上传图片或视频，输入/上传文字介绍（或由 AI 自动生成），选择你的克隆语音，一键生成带口播、字幕、转场和配乐的短视频。
**零 Key 可用**；填入大模型 / 声音克隆 / 素材库 Key 后自动升级为云端能力。

---

## 快速开始

```bash
./start.sh
```

打开 <http://127.0.0.1:8765>。首次运行自动创建 `.venv` 并安装依赖（Python 3.10+，ffmpeg 由 `imageio-ffmpeg` 自带）。停止：`pkill -f run.py`。

---

## 使用流程（四步向导）

1. **上传素材**：拖拽或点击上传图片/视频（支持 jpg / png / **heic** / mp4 / mov 等，可一次多选）。
   - **拖动卡片可调整顺序**，顺序即视频展示顺序
   - 支持项目新建、切换、重命名与删除
   - **🌐 在线素材**（可选）：配置 Pexels / Pixabay Key 后按关键词搜索带封面的空镜视频并一键加入
2. **文案与配音**：
   - **✍ 输入 / 上传文字**：直接粘贴文字介绍，或上传 `.txt` / `.md` / `.docx` 文档自动提取正文
   - **✨ AI 自动生成**：输入主题、风格、目标时长与补充要点，调用已配置的大模型（无 Key 时用本地模板）生成口播文案
   - **🎙 克隆语音主流程直达**：支持在主界面一键**试听音色**、**调节语速**，或点击「克隆我的声音」直达录音/上传克隆；已克隆音色自动置顶并优先选用
   - 支持横屏（16:9）/ 竖屏（9:16），以及「按素材顺序均匀分配」或「按文案关键词智能匹配」
3. **分镜确认**：每句文案对应一个镜头，可直接修改口播文案、下拉切换该句绑定的图片/视频（缩略图实时更新），清空某句则该镜不出镜。
4. **生成视频**：选画质（标准/高清）、转场（含随机）、BGM（自动配乐/随机/关闭）、片头片尾、数字人出镜、生成版本数（支持全分辨率混剪多版本）→ 生成 → 播放/下载。

---

## 引擎设置（右上角 ⚙）

| 能力 | 零 Key 默认 | 配置后 |
|---|---|---|
| **声音克隆** | — | 上传 10~30 秒人声或浏览器直接录音 → **Fish Audio / ElevenLabs / 小米 MiMo** 克隆成自己的音色，主界面自动置顶「★克隆」 |
| **AI 文案** | 本地模板 | **多厂商 LLM**：DeepSeek / 通义千问 / Kimi / 智谱 / 硅基流动 / 火山方舟 / OpenAI / **小米 MiMo** / **Ollama 本地** / 自定义（OpenAI 兼容） |
| **配音 TTS** | edge-tts（免费在线） | Azure Speech / MiniMax / ElevenLabs / 硅基流动 / Fish Audio / **小米 MiMo**（9 个预置音色）/ OpenAI TTS / macOS `say` |
| **在线素材** | — | Pexels / Pixabay（免费注册 Key）搜索视频并下载 |
| **BGM** | 内置 29 首（MIT） | 自动配乐 / 随机 / 关闭 / 音量 |
| **转场** | 淡入淡出 | 6 种预设 + 随机（从 20 种自然转场里挑）+ 58 种底层 `xfade` 支持 |

> Key 保存在本地 `data/settings.json`（接口返回脱敏为 `***`，环境变量注入的密钥不会落盘）。

---

## 项目结构

```
视频制作/
├── run.py / start.sh / requirements.txt
├── app/
│   ├── main.py             # FastAPI 路由、分镜预览、一键生成、多版本混剪、文本提取
│   ├── providers.py        # 多厂商 LLM 接入（预设 + 统一 chat + 连通性测试）
│   ├── tts.py              # 多厂商 TTS + 词级字幕时间轴 + 瞬时错误自动重试
│   ├── voice_clone.py      # 声音克隆（Fish Audio / ElevenLabs / 小米 MiMo）
│   ├── stock.py            # Pexels / Pixabay 在线素材搜索与安全下载
│   ├── bgm.py              # 内置 BGM 曲库
│   ├── script_gen.py       # 文案生成（本地模板 + LLM 生成/改写）
│   ├── realestate.py       # 房产模板脚本引擎（兼容保留）
│   ├── render.py           # 渲染管线（58 转场/混剪/BGM/数字人/ASS 字幕）
│   ├── avatar.py           # 本地数字人引擎（Pillow，静态背景与遮罩预渲染缓存）
│   ├── analyzer.py / matcher.py / themes.py / models.py / store.py / config.py / ffmpeg_utils.py
│   ├── resources/bgm/      # 内置 BGM（29 首，MIT）
│   └── static/             # 四步向导式前端（index.html / app.js / styles.css）
└── data/
    ├── settings.json       # 用户设置（自动生成）
    ├── cloned_voices.json  # 克隆音色记录
    └── projects/<id>/      # 每个视频项目
```

## 主要 API

| 方法 | 路径 | 说明 |
|---|---|---|
| GET/POST | `/api/settings` | 多厂商设置（脱敏） |
| POST | `/api/settings/test-llm` / `test-tts` | 测试大模型 / 试听配音（支持未保存临时配置） |
| POST | `/api/extract-text` | 提取 `.txt` / `.md` / `.docx` 文本内容 |
| POST | `/api/projects/{pid}/storyboard-preview` | 通用分镜预览（文字拆句或 AI 生成 → 分配到素材） |
| POST | `/api/projects/{pid}/auto-build` | 一键生成视频（支持通用模式与房产兼容模式） |
| POST | `/api/projects/{pid}/remix` | 批量混剪多版本 |
| POST | `/api/voices/clone` | 上传录音克隆音色（Fish Audio / ElevenLabs / 小米 MiMo） |
| GET / DELETE | `/api/voices/cloned` | 查询 / 删除已克隆音色 |
| GET / POST | `/api/stock/search` / `stock/add` | 在线素材搜索与加入项目 |
| GET | `/api/bgm` / `/api/bgm/{name}` | 内置 BGM 列表 / 播放 |

## 常见问题

- **没有 Key 能跑吗？** 能：本地模板文案 + edge-tts + 内置 BGM + 本地剪辑，完整出片。
- **怎么用自己的克隆声音？** 第 2 步点「🎙 克隆我的声音」→ 选服务商并填 Key → 录制或上传 10~30 秒清晰人声（至少 3 秒）→ 点「上传并克隆音色」。克隆完成后会自动选中该音色，可直接在第 2 步点「▶ 试听」或继续生成视频。
- **成片在哪？** `data/projects/<项目id>/output/final_<时间戳>.mp4`，混剪版本为 `..._v0.mp4` 等。
