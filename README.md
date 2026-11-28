<div align="center">

# 逐渐完善的预知眼

**智能清洗 × 三模门控（纯文本 / 图文混合 / 视觉证据）× 意图驱动 × ASR 补全的 B 站视频理解插件**

[![AstrBot](https://img.shields.io/badge/AstrBot-%3E%3D4.16%2C%3C5-0ea5e9)](https://github.com/AstrBotDevs/AstrBot)
[![License](https://img.shields.io/badge/License-MIT-22c55e)](LICENSE)
[![Python](https://img.shields.io/badge/Python-3.10%2B-3b82f6)](https://www.python.org/)
[![Platform](https://img.shields.io/badge/Platform-OneBot%20v11%20%2F%20QQ-8b5cf6)](https://docs.astrbot.app)

</div>

---

> **项目缘起**：本项目是在 [AcceleratorYue / astrbot_plugin_bilibili_eyes](https://github.com/AcceleratorYue/astrbot_plugin_bilibili_eyes)（原项目「B站之眼」：子代理看 B 站视频，主模型用自己的语气回复）的基础上重构演进而来。感谢原作者的开源工作。

## 简介

**逐渐完善的预知眼** 是一个面向 [AstrBot](https://github.com/AstrBotDevs/AstrBot) 的 B 站视频理解插件。它把一条 B 站链接变成一份**客观、结构化、可追溯**的内容报告：先抓取元数据、字幕、官方章节、高能进度条、弹幕与评论，再按内容特征与用户提问做**三模自适应门控**——纯口播教程走**纯文本纲要**（秒级、零视觉 Token），代码/PPT/评测/开箱等依赖画面的字幕视频走**图文混合模式（HYBRID）**（优先用 B 站原生雪碧图零 ffmpeg 轻量看图），二次元切片与完整游戏实况走**视觉证据链**（一次解码同时产出场景联表与底栏操作栏时间带，交给视觉模型按「画面可复核 / 观众提供 / 推断」三档证据还原内容）；没有可信字幕时，按需接入并发分块 ASR 补齐台词。

插件默认以「工具属性优先」输出高信息密度的 Markdown 报告，同时支持通过 `delivery_style` 切换为**跟随主模型人设（`persona`）**或**极简要点速览（`brief`）**；无论哪种风格，拿不准的信息一律写入「不确定项」，绝不编造未出现的操作或台词。

> **English abstract**: An AstrBot plugin for Bilibili video understanding. It cleans subtitles, official chapters (`view_points`), high-energy curve (`pbp`), danmaku, comments, and descriptions, then picks a processing mode (pure text outline, lightweight HYBRID sprite-sheet vision, or full visual evidence with single-pass ffmpeg contact sheets + bottom-HUD timeline strips), optionally transcribes audio via concurrent chunked ASR with real segment timestamps, and delivers a grounded report in `tool`, `persona`, or `brief` style. Supports intent-driven questions, multi-video session comparison, region-aware frame inspection (`/看帧`), and a zero-dependency standard-library Bilibili client.

---

## 特性

- **三模自适应门控 + 游戏实况优先**：按字幕密度、目录、高能曲线、视觉线索与用户提问自动选择「纯文本纲要 / 图文混合（HYBRID）/ 视觉证据」路线；游戏实况优先判定（即使自带时间轴目录也不会退化为盲看），额外生成底栏 HUD 时间带。
- **图文混合轻量看图（HYBRID）**：对代码、PPT、评测、开箱、图表、穿搭等依赖画面的字幕视频，或提问含时间点的视频，优先拉取 B 站原生雪碧图（`videoshot`）按锚点裁切拼表，零 ffmpeg 解码即可补齐画面信息。
- **意图驱动观看**：发链接时直接附带问题或时间点（如 `@bot 看看这个 02:30 的配置表`），插件自动提取提问置顶注入分析提示词，并把提问时间点作为最高优先级的抽帧锚点。
- **单次解码采样 + 智能选帧**：一次 ffmpeg 连流同时产出场景缩略图与底栏 HUD 原图（374 秒 1080P 实测约 10 秒）；选帧自动惩罚黑屏/过曝转场并向弹幕/高能曲线/官方章节/提问时间点加权；横屏自动按边缘密度选左/中/右窗口，竖屏取底部通栏；多 P 视频按 `{bvid}_{cid}` 独立缓存。
- **操作轴证据**：底栏时间带按 4×8 格排列，保留费用/技能卡/血条原图；提示词要求每个「可复核操作」都能对上格内时间，读不清就写「不可辨识」。
- **多源清洗与字幕可信度校验**：合并官方章节（`view_points`）、简介与前 10 条高赞评论野生目录、弹幕与高能进度条（`pbp`）波峰、评论区文字轴；AI 字幕与主题零交集时判为 `suspect` 拦截，字幕接口 `wbi/v2` 为空时自动回退 `player/v2`。
- **并发分块 ASR 与真实时间戳**：长音频按 300 秒分块并发转录（最多 3 路并发），复用有效磁盘缓存避免重复计费；OpenAI 兼容引擎优先请求 `verbose_json` 保留真实分段时间戳；支持小米 MiMo 与硅基流动 SenseVoiceSmall，且按视频领域隔离专有术语纠偏。
- **多视频会话记忆与横向对比**：单会话 30 分钟内最多记住最近 5 个视频，支持持续追问细节，也支持直接问「这两个视频哪个更好 / 对比一下」自动注入双视频摘要作答。
- **区域精查与 `/看帧` 指令**：`bilibili_transcript` 按关键词/时间段检索多 P 原文；`bilibili_frame` 支持本地缓存直命中、区间连拍（`end_time`）、区域放大（`top`/`bottom`/`center`/`left`/`right`）与直接发图；也可用 `/看帧 02:30 [region]` 手动截 1080P 帧发群。
- **三种交付风格 & 可选附带关键帧**：通过 `delivery_style` 自由切换 `tool`（客观结构化报告）/ `persona`（主模型人设自然改写）/ `brief`（极简要点速览）；可选开启 `send_keyframe_image` 在总结时附带一张代表性关键帧图。
- **视频级缓存与 Single-Flight**：同视频在 `video_cache_ttl_minutes` 内复用报告，并发重复请求自动合并为单次执行。
- **可视化设置页**：在 AstrBot 插件详情页打开「设置」视图，扫码登录、26 项配置、密钥显式清空、缓存清理、最近观看与运行诊断都在一个页面里；保存后热重载，无需重启。
- **扫码登录与完整 Cookie**：管理员发 `/bili登录` 即可扫码绑定 B 站账号，透传 SESSDATA / `bili_jct` / `DedeUserID` 解锁 1080P 与更稳的字幕/评论接口。
- **零重型依赖**：线程安全可复用 `BiliClient` 基于标准库实现（IPv4 强制连接、5 跳短链追踪、WBI 动态签名、自动 buvid、412 退避），不依赖 `bilibili-api` 等第三方包。
- **并发与频控**：独立线程池 + 信号量限流，支持每日配额、会话冷却、管理员豁免（仅确认有效视频引用后扣减配额，斜杠指令不重复触发）。

---

## 工作原理

```
                        用户触发（斜杠指令 / @bot + 链接 + 提问 / 小程序卡片 / 引用回复）
                                          │
                                          ▼
┌──────────────────────────────────────────────────────────────────────────────┐
│ 1. 采集层 (core/client)                                                       │
│    • BiliClient：线程安全复用、强制 IPv4、5 跳 b23 跳转、WBI 轮转、自动 buvid  │
│      —— 1080P 选流、字幕+官方章节 view_points、高能曲线 pbp、原生雪碧图、评论   │
│    • CardExtractor：穿透 QQ 小程序 Ark 卡片与引用回复链，提取 BV 号并保留 ?p=N │
│    • MediaExtractor：ffmpeg 抽音轨 / 单帧与区间连拍截帧（保留原始分辨率）       │
└──────────────────────────────────┬───────────────────────────────────────────┘
                                   ▼
┌──────────────────────────────────────────────────────────────────────────────┐
│ 2. 清洗提纯层 (core/cleaner)                                                  │
│    • text_cleaner：简介去广（16行/1200字）、多源目录挖掘、字幕合并、评论去噪   │
│    • danmaku_cleaner：弹幕密度分桶 + 高能进度条 pbp 波峰融合、梗词云           │
│    • asr_cleaner：ASR 幻觉剔除、按领域隔离术语纠偏、支持真实分段时间戳         │
│    • evidence：字幕可信度校验（错配 AI 字幕拦截）、评论区文字轴挖掘、实况识别   │
└──────────────────────────────────┬───────────────────────────────────────────┘
                                   ▼
┌──────────────────────────────────────────────────────────────────────────────┐
│ 3. 三模门控路由 (core/gating) + Single-Flight / 视频缓存                      │
│    ├─ 游戏实况（最高优先级）：场景联表 + 底栏 HUD 操作栏时间带（15–40s）       │
│    ├─ 模式 A（TEXT_OUTLINE）：纯口播目录 + 高字速 → 纯文本纲要（3–8s）         │
│    ├─ 模式 C（HYBRID）：视觉线索/提问含时间点 → 字幕 + 雪碧图轻量看图（5–12s） │
│    └─ 模式 B（VISUAL_MEME）：字幕稀疏/弹幕高能 → 场景联表 + 视觉模型（10–25s） │
└──────────────────────────────────┬───────────────────────────────────────────┘
                                   ▼
┌──────────────────────────────────────────────────────────────────────────────┐
│ 4. 证据与提炼 (core/media + core/perception)                                  │
│    • sampler：雪碧图裁切 / 单次 ffmpeg 解码、黑帧惩罚 + 锚点选点、区域裁切     │
│    • prompt_builder：教程 / 混合 / 梗向 / 游戏实况四套 Prompt + 交付风格指令   │
│    • session_store：30 分钟多视频记忆（5 条/会话）+ 对比；transcript_store：   │
│      72 小时按 {bvid}_{cid} 隔离原文缓存                                      │
│    • 子代理提炼事实 → 按 delivery_style 注入主模型 → 交付回复（可附带关键帧）   │
└──────────────────────────────────────────────────────────────────────────────┘
                                   ▲
                                   │  views/settings（设置页）→ register_web_api
                                   │  core/web：状态 / 26 项配置 / 扫码 / 缓存 / 诊断
```

**数据流**：`B站 API → CleanedVideoBundle（强类型数据契约）→ GatingPlan → 结构化报告 → 主模型回复`。所有中间产物都有 dataclass 定义（见 `core/models.py`），便于单独测试与替换。

---

## 环境要求

| 项 | 要求 | 说明 |
| --- | --- | --- |
| AstrBot | `>=4.16,<5` | 核心功能在 **4.29.1** 实测通过；可视化设置页按 Plugin Views 文档实现，需要支持 `views/` 与 `register_web_api` 的版本 |
| Python | 3.10+ | 使用 AstrBot 自带运行环境即可 |
| 消息平台 | OneBot v11（`aiocqhttp`） | 依赖 QQ 小程序卡片/引用回复的解析 |
| 网络 | 可访问 B 站 API | 中国大陆网络通常无需代理 |
| ffmpeg | 可选（视觉模式与 ASR 必需） | 可装系统包，或用配置项指定绝对路径 |
| Pillow | 随 AstrBot 提供 | 用于场景联表 / HUD 时间带合成（延迟导入，缺失时退回散帧） |
| qrcode | 可选（requirements.txt 会自动安装） | 本地渲染登录二维码；缺失时设置页/指令只显示登录链接 |

---

## 安装

### 方式一：WebUI 插件市场（推荐）

1. 打开 AstrBot WebUI → **插件** → 插件市场；
2. 搜索 `astrbot_plugin_bilibili_watch`，或在「从 URL 安装」中填入本仓库地址；
3. 安装后到插件配置页按需填写参数（见[配置](#配置)）；
4. 重启 AstrBot 或点击插件页的「重载」。

> 从 URL / 压缩包安装时，AstrBot 会读取 `metadata.yaml` 并把插件目录重命名为其中的 `name`，因此仓库名与本插件名不同也不影响安装。

### 方式二：手动安装

```bash
cd <AstrBot>/data/plugins
# 注意：目录名必须显式指定为 metadata.yaml 里的 name
git clone https://github.com/kermond369-nsis/astrbot_plugin_bilibili_watch_Evolution.git astrbot_plugin_bilibili_watch
```

> 手动复制/解压时同样要保证目录名为 `astrbot_plugin_bilibili_watch`，否则 AstrBot 会把它当成另一个插件（配置与数据目录都会变）。
> AstrBot 通常会自动安装 `requirements.txt`（`qrcode`）；如果设置页二维码显示为纯链接，可在 AstrBot 的 Python 环境执行
> `pip install -r requirements.txt` 后重载插件。

### 方式三：AstrBot 运行在 Docker 中

把插件放进映射到容器的 `data/plugins` 卷：

```yaml
# docker-compose.yml（AstrBot 侧）
services:
  astrbot:
    volumes:
      - ./data:/AstrBot/data          # 插件、配置、数据库都在这里
      # 或单独挂载插件：
      # - ./plugins/astrbot_plugin_bilibili_watch:/AstrBot/data/plugins/astrbot_plugin_bilibili_watch
```

容器内需要 ffmpeg 才能使用视觉/ASR 能力，可在镜像构建时安装，或改用宿主机的 ffmpeg 路径（通过 `ffmpeg_path` 配置项）。

### 安装后自检

插件加载成功时，日志会输出：

```text
[预知眼] 插件已加载 (版本 1.2.0，智能清洗与双模门控模式)
```

同时 AstrBot 会注册三个 LLM 工具：

```text
Added llm tool: bilibili_watch
Added llm tool: bilibili_transcript
Added llm tool: bilibili_frame
```

在群内发送 `/bili状态`，应返回登录状态、ASR 引擎与 FFmpeg 探测结果。
在 WebUI 插件详情页应能看到「设置」视图；打开后「概览」页会显示运行状态与最近观看。

---

## 配置

### 配置优先级

由高到低：

1. **AstrBot WebUI 插件配置页**（写入 `data/config/astrbot_plugin_bilibili_watch_config.json`）；
2. **插件目录下的 `config.json`**（适合 Docker volume 挂载 / 便携部署）；
3. **环境变量**（适合容器注入）；
4. 代码内置默认值。

### 参数说明

| 键 | 面板标签 | 类型 | 默认值 | 说明 |
| --- | --- | --- | --- | --- |
| `sessdata` | B站登录凭据 SESSDATA | string | `""` | 留空为游客态（360P/480P，字幕接口易报 `-101`）。推荐用 `/bili登录` 扫码，扫码凭据优先于此项。 |
| `asr_provider` | 语音识别服务商 | string | `none` | `none` / `mimo` / `siliconflow`，仅在视频无官方字幕时触发。 |
| `mimo_api_key` | MiMo API Key | string | `""` | `asr_provider=mimo` 时必填。 |
| `siliconflow_api_key` | 硅基流动 API Key | string | `""` | `asr_provider=siliconflow` 时必填。 |
| `vision_provider_id` | 视觉子代理模型 ID | string | `""` | 留空跟随 **AstrBot 全局默认对话模型**（不是当前会话模型）；填写 Provider ID 可强制指定，例如 `xiaomi/mimo-v2.6-flash`。 |
| `gameplay_mode` | 游戏实况判定 | string | `auto` | `auto` 自动识别 / `on` 强制生成 HUD 时间带 / `off` 关闭游戏分支。 |
| `mimo_base_url` | MiMo 接口地址 | string | `https://api.xiaomimimo.com/v1` | 一般无需修改；自建代理或兼容接口时才改。 |
| `siliconflow_base_url` | 硅基流动接口地址 | string | `https://api.siliconflow.cn/v1` | 一般无需修改；自建代理或兼容接口时才改。 |
| `siliconflow_model` | 硅基流动模型名 | string | `FunAudioLLM/SenseVoiceSmall` | 替换模型时需保证音频接口协议一致。 |
| `ffmpeg_path` | FFmpeg 路径 | string | `""` | 留空按 `PATH → imageio-ffmpeg` 顺序自动探测。 |
| `user_daily_quota` | 每用户每日次数 | int | `20` | `0` 表示不限制。 |
| `quota_exempt_admins` | 管理员豁免次数限制 | bool | `true` | 群管理员与 AstrBot 管理员豁免。 |
| `cooldown_seconds` | 同会话冷却（秒） | int | `15` | 同一会话两次请求的最小间隔，`0` 表示不限制。 |
| `ack_enabled` | 收到视频先回执 | bool | `true` | 先回一句「我去看看这个视频」，缓解等待焦虑。 |
| `ack_template` | 回执文案 | string | `我去看看这个视频，稍等一下～` | 可自定义口吻。 |
| `wait_notice_enabled` | 催更时提示进度 | bool | `true` | 观看期间群友催促时回复已耗时与阶段；`/stop`、`/reset`、`/new`、`/help` 仍正常放行。 |
| `asr_max_seconds` | ASR 最长秒数 | int | `1800` | 单个视频最多转录多少秒；长视频分块处理，默认 30 分钟封顶。 |
| `asr_chunk_seconds` | ASR 分块秒数 | int | `300` | 每块音频长度；单块失败不影响其它块。 |
| `frame_budget_cap` | 场景帧上限 | int | `36` | 场景联表最多抽多少帧，游戏实况按片长加权后截断。 |
| `hud_sheet_max` | HUD 时间带张数 | int | `6` | 游戏实况底栏时间带最多几张（每张 32 格）；张数越多覆盖越全，视觉 Token 越多。 |
| `keep_frame_dirs` | 帧缓存保留数 | int | `6` | 保留最近多少个视频的截图缓存。 |
| `transcript_ttl_hours` | 原文缓存小时 | int | `72` | 字幕/ASR 原文缓存保留时间，供 `bilibili_transcript` 二次查询。 |
| `delivery_style` | 回复交付风格 | string | `tool` | `tool` 客观结构化报告 / `persona` 跟随主模型人设 / `brief` 极简要点速览。 |
| `hybrid_visual_enabled` | 图文混合轻量看图 | bool | `true` | 开启后，代码/PPT/评测/开箱等依赖画面的字幕视频也会轻量看图（优先雪碧图）补齐视觉证据。 |
| `video_cache_ttl_minutes` | 报告缓存分钟 | int | `30` | 同视频解析报告的缓存有效期（分钟），`0` 表示禁用缓存，最大 `1440`（24 小时）。 |
| `send_keyframe_image` | 自动附带关键帧图 | bool | `false` | 开启后，发送视频总结时自动附带一张最具代表性的关键帧截图。 |

> 上面 26 项字段都可以在「设置 → 对应分组」里修改；`mimo_base_url`、`siliconflow_base_url`、
> `siliconflow_model` 收在 ASR 分组的「高级选项」里。

### 环境变量

| 变量 | 对应配置键 |
| --- | --- |
| `BILI_SESSDATA` | `sessdata` |
| `ASR_PROVIDER` | `asr_provider` |
| `MIMO_API_KEY` | `mimo_api_key` |
| `SILICONFLOW_API_KEY` | `siliconflow_api_key` |
| `FFMPEG_PATH` | `ffmpeg_path` |
| `VISION_PROVIDER_ID` | `vision_provider_id` |

### `config.json` 示例

把 `config.example.json` 复制为 `config.json` 后填写。**该文件已被 `.gitignore` 忽略，请勿提交真实 Key。**

```json
{
  "sessdata": "",
  "asr_provider": "mimo",
  "mimo_api_key": "sk-your-mimo-key-here",
  "siliconflow_api_key": "",
  "vision_provider_id": "",
  "gameplay_mode": "auto",
  "mimo_base_url": "https://api.xiaomimimo.com/v1",
  "siliconflow_base_url": "https://api.siliconflow.cn/v1",
  "siliconflow_model": "FunAudioLLM/SenseVoiceSmall",
  "ffmpeg_path": "",
  "user_daily_quota": 20,
  "quota_exempt_admins": true,
  "cooldown_seconds": 15,
  "ack_enabled": true,
  "ack_template": "我去看看这个视频，稍等一下～",
  "wait_notice_enabled": true,
  "asr_max_seconds": 1800,
  "asr_chunk_seconds": 300,
  "frame_budget_cap": 36,
  "hud_sheet_max": 6,
  "keep_frame_dirs": 6,
  "transcript_ttl_hours": 72,
  "delivery_style": "tool",
  "hybrid_visual_enabled": true,
  "video_cache_ttl_minutes": 30,
  "send_keyframe_image": false
}
```

---

## 使用

### 可视化设置页（推荐）

安装并启用插件后，在 AstrBot WebUI 的「插件」页找到 **逐渐完善的预知眼**，点击插件卡片进入详情页，
打开「设置」视图即可。页面分十栏：

| 页面 | 内容 |
| --- | --- |
| 概览 | 登录/ASR/FFmpeg/视觉模型/帧缓存状态卡、最近观看、运行信息 |
| 登录 | 二维码扫码、倒计时、账号信息、退出登录 |
| 连接与登录 | SESSDATA（手动）、FFmpeg 路径 |
| 模型与实况 | 视觉子代理 Provider、游戏实况判定 auto/on/off |
| ASR | 服务商、两家 Key、接口地址/模型、最长转录与分块长度 |
| 画面证据 | 图文混合轻量看图开关、场景帧上限、HUD 时间带张数、帧缓存保留数 |
| 交互与频控 | 回复交付风格、自动附带关键帧图、每日额度、管理员豁免、冷却、回执与催更提示 |
| 缓存与原文 | 报告缓存时长、原文缓存时长 |
| 缓存 | 截图/原文/二维码/临时音频的占用与分类清理 |
| 诊断 | Python/平台/FFmpeg/配置路径/已注册接口、恢复默认 |

- 表单有前端校验 + 服务端白名单校验；密钥输入框留空表示保持原值，点「清除」才会清空。
- 保存写入 AstrBot 的插件配置（`save_config_async`），并热重载插件内配置、FFmpeg 路径与原文缓存 TTL。
- 底部会出现「有 N 项未保存」的提示条；`Ctrl/Cmd + S` 也可保存。
- 登录成功后凭据写入 `data/plugin_data/astrbot_plugin_bilibili_watch/credentials.json`，优先于设置里手填的 SESSDATA。

![设置页概览](docs/settings-overview.jpg)
![扫码登录](docs/settings-login.jpg)

> 截图为本地 mock 数据，仅用于展示布局；实际页面跟随 AstrBot 亮/暗主题。

> 可视化视图依赖较新的 AstrBot（Plugin Views）。如果你的 AstrBot 版本较旧、插件详情页看不到「设置」，
> 仍可使用下面的指令与 `_conf_schema.json` 配置面板，功能不受影响。

### 指令

| 指令 | 别名 | 权限 | 示例 | 说明 |
| --- | --- | --- | --- | --- |
| `/看视频` | `bwatch` | 全员 | `/看视频 BV1xx411c7m9 02:30讲了啥` | 触发完整清洗与三模门控分析，可附带重点提问。 |
| `/看帧` | `bframe` | 全员 | `/看帧 02:30 [top\|bottom\|center\|left\|right]` | 从当前会话最近视频截取 1080P 关键帧并直接发图，可指定区域放大。 |
| `/看主页` | `bup` | 全员 | `/看主页 2` | 查询 UP 主等级、签名、粉丝数与近期投稿。 |
| `/bili状态` | `bili_status` | 全员 | `/bili状态` | 查看登录态、画质、ASR、交付风格、图文混合看图与 FFmpeg 状态。 |
| `/bili登录` | `bili_login` | 管理员 | `/bili登录` | 申请扫码登录二维码（180 秒有效），成功后解锁 1080P。 |
| `/bili注销` | `bili_logout` | 管理员 | `/bili注销` | 清除本地扫码凭据，回退游客态。 |

> 唤醒前缀以 AstrBot 全局配置为准（默认 `/`）。指令需在私聊或群内唤醒后发送。

### 自然语言、意图驱动与卡片触发

- **`@bot` + 链接 + 提问**：`@小助手 看看这个 https://www.bilibili.com/video/BV1... 02:30 那个跑分表写了什么`，插件会自动剥离链接提取提问与时间点，置顶注入分析提示并优先锚定该时刻抽帧。
- **小程序卡片**：群友从 B 站 App「分享到 QQ」发出的卡片，或**引用该卡片再 `@bot`**，插件会遍历消息树提取真实 BV 号并保留 `?p=N` 分 P 参数。
- **短链**：`https://b23.tv/xxxx` 会通过 IPv4 安全重定向（最多 5 跳）解析最终地址与分 P。

### 图文混合模式（HYBRID）与交付风格

- **图文混合轻量看图（`hybrid_visual_enabled`）**：传统纯文本模式虽然快，但遇到代码演示、PPT、硬件跑分、开箱对比、穿搭/美食等「画面里有关键信息」的字幕视频容易漏掉图表与外观。开启后，插件会在保留完整字幕的同时，优先拉取 B 站原生雪碧图（`videoshot`，无需启动 ffmpeg）按锚点拼出轻量联表交给视觉模型互补分析。纯口播知识类视频仍保持纯文本秒级路线。
- **回复交付风格（`delivery_style`）**：
  - `tool`（默认）：客观结构化 Markdown 报告，高信息密度、证据分级；
  - `persona`：保留事实与证据底线，由主模型按自身人设与群聊口吻自然转述；
  - `brief`：极简要点速览，适合群聊快速扫一眼核心结论。
- **自动附带关键帧（`send_keyframe_image`）**：开启后，总结完视频会自动把首张代表性场景图发到群里（默认关闭）。

### 30 分钟多视频追问与横向对比

视频处理完成后，单会话 30 分钟内最多保留**最近 5 条视频**的记忆。期间可直接追问细节或做横向对比：

- 「刚才那个视频里练度要求是啥？」
- 「UP 主置顶评论写了什么？」
- 「这两个视频哪个更值得买？对比一下区别」—— 会话中存在 ≥2 条视频时，自动注入双视频摘要供主模型对比。

主模型基于已提炼的事实作答，不会重复抓取 B 站；如果仍需核对细节，主模型还可按需调用：

- `bilibili_transcript`：按关键词或时间范围检索多 P 字幕/ASR 原文；
- `bilibili_frame`：按单时间点或时间区间（`end_time`）取 1080P 帧与局部放大（`top`/`bottom`/`center`/`left`/`right`），支持本地帧缓存秒级命中或直接发图到聊天（`send_to_chat`）。

### 完整游戏视频与操作轴

游戏实况（按标题/标签/分区识别）会额外生成**底栏操作栏时间带**：每 1.95 秒左右一格，保留费用数字、技能卡、血条原图，4×8 格拼成一张；默认 6 张覆盖约 6 分钟，张数可在设置里调到 1–12。横屏合成时自动在左/中/右三个窗口中选边缘最密的一段，竖屏直接用底部通栏。配合场景联表，模型能按时间读到：

- 费用从 8 掉到 4（说明发生了一次 4 费技能）；
- 技能卡高亮/冷却/变灰、角色切入立绘、阶段血条变化；
- 评论区观众手写的文字轴（单独标注「观众提供」，不冒充视频事实）。

提示词把结论强制分成三档：**画面可复核 / 观众提供 / 推断**。采样间隔之间没有看到的部分，只能写「期间可能还有未采样到的操作」；读不清的角色/技能写「不可辨识」。因此完整的 30 秒循环轴仍可能需要人工复核，但不会再出现「模型凭空编一套轴」的情况。

> 如果视频的 B 站 AI 字幕与标题/标签/评论的专有名词零交集（典型是错配到另一条视频的字幕，或音轨本身就是与画面无关的内容），插件会把它判为 `suspect` 并在分析材料中剔除，同时在报告里注明；配置 ASR 后会用音频转录替代，并把「音轨内容可能与画面无关」标出来。

### 登录与画质

| 场景 | 画质 | 字幕/评论 |
| --- | --- | --- |
| 游客态 | 360P / 480P | 易触发 `-101`、`-352` 风控 |
| 扫码登录 / 已配 SESSDATA | 1080P（`qn=120` 请求，实际取最高可用） | 稳定获取 CC/AI 字幕 |

扫码流程：管理员发送 `/bili登录` → 手机 B 站 App 扫码确认 → 凭据写入 `<AstrBot>/data/plugin_data/astrbot_plugin_bilibili_watch/credentials.json` → 立即生效，无需重启。

二维码在**本地渲染**（`qrcode` 库，写入插件数据目录），含 `qrcode_key` 的登录链接不会发送给任何第三方服务；若环境未安装 `qrcode` 库，则退化为只发送文本链接。

> 建议使用**小号**登录。凭据以明文 JSON 保存在插件数据目录，请勿将 `data/` 提交到公开仓库。

---

## 测试

仓库提供离线单测与在线联调两套脚本。**在线联调所需的 Key 一律通过环境变量传入，不得写入任何文件。**

### 离线测试（不联网、无需 Key）

```bash
python tests/test_cleaners.py     # 清洗、目录挖掘、弹幕/高能曲线、三模门控路由
python tests/test_perception.py   # 帧预算、场景选点、字幕可信度、文字轴、多视频对比、交付风格
python tests/test_transcript.py   # 时间点解析、按 cid 隔离的原文缓存写入/检索/过期
python tests/test_web.py          # 26 项配置 4 处对齐、校验、respect_empty_keys、缓存清理
python tests/test_web_api.py      # 设置页 Web API：保存/热重载/显式清空/扫码/缓存/任务保护
python tests/test_asr.py          # ASR 幻觉剔除、领域隔离术语纠偏、分段时间戳
python tests/test_client_auth.py  # BiliClient 线程安全/b23 跳转/?p=N/原生信号/Cookie/verbose_json
python tests/test_media_vision.py # 黑帧惩罚/锚点选点、雪碧图裁切、区域裁切、缓存命中、区间连拍
python tests/test_main_flow.py    # main.py 全链路离线集成（意图/HYBRID/Single-Flight/工具与指令）
python tests/test_repo_hygiene.py # 版本一致性、配置 schema、敏感文件
```

> 离线单测通过 `tests/stub/astrbot` 注入最小 `astrbot.api.logger`；发布代码不允许使用 Python 内置 `logging` 回退。

### 在线联调（需要网络与对应 Key）

```bash
# B 站抓取与清洗链路（无需 Key，公开视频）
python tests/live/test_bili_client_live.py

# 小米 MiMo ASR（合成音频，验证握手）
export MIMO_API_KEY="sk-***"        # Windows: $env:MIMO_API_KEY = "sk-***"
python tests/live/test_mimo_live.py

# 硅基流动多语言 ASR（日语/韩语/中文）
export SILICONFLOW_API_KEY="sk-***"
python tests/live/test_siliconflow_live.py
```

| 脚本 | 依赖 | 覆盖范围 |
| --- | --- | --- |
| `tests/test_cleaners.py` | 无 | 文本清洗、多源目录提取、弹幕/pbp 波峰、三模与游戏优先路由 |
| `tests/test_perception.py` | Pillow | 帧预算、场景选点、HUD 覆盖与配置、多视频对比、交付风格、联表尺寸 |
| `tests/test_transcript.py` | 无 | 时间点解析、按 `{bvid}_{cid}` 隔离的原文缓存生命周期 |
| `tests/test_web.py` | 无 | 26 项字段 4 处对齐、白名单校验、`respect_empty_keys`、密钥脱敏、缓存安全清理 |
| `tests/test_web_api.py` | 无 | 设置保存/热重载/WebUI 显式清空/扫码登录/缓存清理/任务保护 |
| `tests/test_asr.py` | 无（MiMo 部分可选） | ASR 后处理、领域隔离术语纠偏、真实分段时间戳 |
| `tests/test_client_auth.py` | 无 | `up_extractor` 编码、`b23.tv` 重定向、卡片 `?p=N`、并发安全 `BiliClient`、原生信号、ASR `verbose_json` |
| `tests/test_media_vision.py` | Pillow | 黑帧惩罚/锚点加权选点、雪碧图裁切、`crop_frame_region`、`find_cached_frame`、`extract_frame_range` |
| `tests/test_main_flow.py` | 无（Pillow 可选） | 意图提取、冷却/配额/斜杠防双触发、Single-Flight、视频缓存、HYBRID/雪碧图、`bilibili_frame`/`/看帧` |
| `tests/test_repo_hygiene.py` | 无 | 版本一致性、配置 schema 规范、敏感文件拦截 |
| `tests/live/test_bili_client_live.py` | 网络 | 真实视频元数据、弹幕、评论、字幕抓取 |
| `tests/live/test_mimo_live.py` | `MIMO_API_KEY` | MiMo ASR 协议握手 |
| `tests/live/test_siliconflow_live.py` | `SILICONFLOW_API_KEY` | SenseVoiceSmall 多语言转录 |

---

## 常见问题

### Q1：群里发消息没反应？

1. 确认平台连接正常：AstrBot 日志出现 `[aiocqhttp]` 消息事件；
2. 确认消息是**唤醒**状态（`@bot` 或以唤醒前缀开头）；
3. 检查是否命中冷却（默认 15 秒/会话）或每日配额（默认 20 次/用户）；
4. 查看 `journalctl` 或 WebUI 日志中 `[预知眼]` 的输出。

### Q2：提示接口风控（`-412` / `-352`）？

B 站对未登录、无设备指纹的高频请求有 IP 级流控。

- 用 `/bili登录` 绑定（小号即可），风控率显著下降；
- 适当增大 `cooldown_seconds`；
- 避免短时间内连续请求大量视频。

### Q3：视频没有字幕，能听懂台词吗？

可以。把 `asr_provider` 设为 `mimo`（中文/方言）或 `siliconflow`（日语/韩语/多语言），并填写对应 Key，插件会在无官方字幕（或 AI 字幕疑似错配）时自动抽音轨并发分块转录（默认每块 5 分钟、单视频最长 30 分钟，且优先复用已有原文缓存）。

### Q4：提示找不到 ffmpeg？

```bash
# Ubuntu / Debian
sudo apt update && sudo apt install -y ffmpeg
# 或在配置项 ffmpeg_path 中填写绝对路径
```

完整视觉截帧与 ASR 抽音轨依赖 ffmpeg；纯文本模式与基于 B 站原生雪碧图的图文混合模式（HYBRID）不依赖 ffmpeg。

### Q5：开启 AstrBot「文本转图片」后，公式/emoji 显示异常？

AstrBot 的 t2i 是独立渲染器，与本插件无关：

- **本地渲染**（`t2i_strategy=local`）基于 Pillow，没有公式引擎，`$$...$$` 会原样显示；且需要等宽中文字体与等宽 emoji 字体，否则出现 □ 方框；
- **远程渲染**（`t2i_strategy=remote`）基于无头浏览器，支持 KaTeX 公式与 emoji，官方服务较慢时可自建 [astrbot-t2i-service](https://github.com/AstrBotDevs/astrbot-t2i-service)（`docker run -itd -p 8999:8999 soulter/astrbot-t2i-service:latest`），再在 AstrBot 配置中填写自建地址。

本插件报告中的 Markdown 结构（标题、表格、代码块）在两种渲染方式下都能正常显示。

### Q6：扫码登录一直不成功？

- 二维码 180 秒过期，过期后重新 `/bili登录`；
- 扫码后需在手机端**确认登录**；
- 若网络无法访问 B 站 passport 接口，请检查出口网络。

### Q7：为什么有的视频 3 秒就出报告，有的要 20 多秒？

这是三模门控与多级缓存的设计表现：纯口播教程（字幕完整、字速高）走纯文本模式，3–8 秒；代码/PPT/评测等依赖画面的字幕视频走图文混合（HYBRID）雪碧图轻量看图，约 5–12 秒；二次元切片/手书/无字幕视频走完整画面证据 + 视觉模型，10–25 秒；游戏实况额外产出底栏 HUD，约 15–40 秒。同一视频在报告缓存有效期内几乎秒回，重复观看也会复用 `{bvid}_{cid}` 帧缓存与原文缓存。

---

## 隐私与安全

- **凭据存储**：扫码登录的 SESSDATA 等写入 `<AstrBot>/data/plugin_data/astrbot_plugin_bilibili_watch/credentials.json`（明文 JSON），仅本机可读；`/bili注销` 可随时清除。
- **不外传**：插件的网络请求只发往 B 站 API 与你配置的 ASR 服务商；无遥测、无统计上报。
- **日志**：日志中不打印凭据与 Key；但错误堆栈可能包含 URL（含公开参数）。
- **仓库卫生**：`config.json`、`data/`、`credentials.json`、`*.key`、`.env` 已在 `.gitignore` 中忽略。
- **建议**：使用 B 站小号；不要把 `data/` 目录打包分享。

如发现安全问题，请按 [SECURITY.md](SECURITY.md) 的方式私下报告，不要在公开 Issue 中贴出 Key。

---

## 开发

### 目录结构

```text
astrbot_plugin_bilibili_watch/
├── main.py                    # 插件入口：事件钩子、指令、LLM Tool、编排
├── metadata.yaml              # 插件元信息（名称、版本、平台支持）
├── _conf_schema.json          # WebUI 配置面板 schema（26 项）
├── config.example.json        # 独立配置文件模板
├── views/settings/            # 可视化设置页（index.html / app.js / style.css）
├── .astrbot-plugin/i18n/      # 视图标题与描述（zh-CN / en-US）
├── core/
│   ├── config.py              # 分层配置（WebUI > config.json > 环境变量）
│   ├── models.py              # 强类型数据契约
│   ├── client/                # 线程安全 B 站客户端、卡片解析、媒体抽帧与区间连拍
│   ├── cleaner/               # 文本/弹幕/高能曲线/字幕/ASR 清洗与编排
│   ├── gating/                # 三模门控（纯文本 / 图文混合 / 视觉 + 游戏实况优先）
│   ├── media/                 # 雪碧图裁切、单次解码采样、智能选点、区域裁切、联表合成
│   ├── asr/                   # ASR 引擎抽象与两家实现（支持 verbose_json 时间戳）
│   ├── auth/                  # 扫码登录与凭据持久化
│   ├── perception/            # Prompt、交付风格、字幕可信度、多视频会话/分 P 原文缓存
│   ├── web/                   # 设置页后端：字段规格、校验、缓存、Web API
│   └── utils/                 # 时间点解析等无依赖小工具
├── tests/
│   ├── test_cleaners.py       # 清洗与三模门控离线单测
│   ├── test_perception.py     # 视觉证据/多视频对比/交付风格离线单测
│   ├── test_transcript.py     # 原文缓存离线单测
│   ├── test_web.py            # 设置页字段/校验/缓存离线单测
│   ├── test_web_api.py        # Web API 离线单测
│   ├── test_asr.py            # ASR 清洗离线单测
│   ├── test_client_auth.py    # B 站客户端/鉴权/ASR 引擎离线单测
│   ├── test_media_vision.py   # 选帧/雪碧图/区域裁切/区间连拍离线单测
│   ├── test_main_flow.py      # main.py 全链路集成离线单测
│   ├── test_repo_hygiene.py   # 仓库一致性检查
│   └── live/                  # 需要网络/Key 的联调脚本
└── .github/workflows/ci.yml   # 离线测试 CI
```

### 扩展指引

- **新增清洗规则**：在 `core/cleaner/` 增加纯函数，返回 `CleanedVideoBundle` 所需字段，并在 `tests/test_cleaners.py` 补用例。
- **调整门控阈值**：`core/gating/router.py` 构造参数（字速阈值、弹幕波峰阈值、截帧数）均可注入，便于按内容类型调参。
- **新增 ASR 引擎**：实现 `core/asr/base.py` 的 `BaseASREngine.transcribe`，在 `main.py::_get_asr_engine` 注册，并在 `_conf_schema.json` 增加 `options`。
- **新增平台**：`metadata.yaml` 的 `support_platforms` 控制适配平台；新增平台需自行实现消息卡片解析。

代码风格、提交规范、测试要求与发布流程见 [CONTRIBUTING.md](CONTRIBUTING.md)。

---

## 贡献

欢迎 Issue 与 PR。提交前请阅读 [CONTRIBUTING.md](CONTRIBUTING.md)；请勿在 Issue/PR 中粘贴 API Key、SESSDATA 或他人隐私信息。

## 许可证

本项目基于 [MIT License](LICENSE) 开源。

## 致谢

- [AcceleratorYue](https://github.com/AcceleratorYue) — 原版插件 [astrbot_plugin_bilibili_eyes](https://github.com/AcceleratorYue/astrbot_plugin_bilibili_eyes) 的作者，本项目的缘起；
- [AstrBot](https://github.com/AstrBotDevs/AstrBot) 提供的插件框架与消息平台抽象；
- 小米 MiMo 与硅基流动 SenseVoiceSmall 提供的 ASR 能力；
- 所有提交 Issue 与 PR 的贡献者。

## 免责声明

本项目仅用于学习与个人使用。请遵守 B 站用户协议与 robots 约定，控制请求频率；因使用本插件产生的账号风控、封禁或其他后果由使用者自行承担。

## 变更记录

见 [CHANGELOG.md](CHANGELOG.md)。
