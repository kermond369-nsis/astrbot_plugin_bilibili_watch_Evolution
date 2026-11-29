<div align="center">

# 逐渐完善的预知眼

**v2.0 七分区架构 × 四类内容画像分流 × 零解码雪碧图 + 游戏顶底双带事件 HUD × 意图驱动 × ASR 补全的 B 站视频理解插件**

[![Version](https://img.shields.io/badge/Version-2.0.0-f59e0b)](CHANGELOG.md)
[![AstrBot](https://img.shields.io/badge/AstrBot-%3E%3D4.16%2C%3C5-0ea5e9)](https://github.com/AstrBotDevs/AstrBot)
[![License](https://img.shields.io/badge/License-MIT-22c55e)](LICENSE)
[![Python](https://img.shields.io/badge/Python-3.10%2B-3b82f6)](https://www.python.org/)
[![Platform](https://img.shields.io/badge/Platform-OneBot%20v11%20%2F%20QQ-8b5cf6)](https://docs.astrbot.app)

</div>

---

> **项目缘起**：本项目是在 [AcceleratorYue / astrbot_plugin_bilibili_eyes](https://github.com/AcceleratorYue/astrbot_plugin_bilibili_eyes)（原项目「B站之眼」：子代理看 B 站视频，主模型用自己的语气回复）的基础上重构演进而来。感谢原作者的开源工作。

## 简介

**逐渐完善的预知眼 v2.0** 是一个面向 [AstrBot](https://github.com/AstrBotDevs/AstrBot) 的 B 站视频理解插件。它采用清晰解耦的**七分区架构**（`bili / ingest / vision / profiles / engine / bot / web`），把一条 B 站链接转化为**客观、结构化、可复核**的内容报告：

1. **纯口播（`speech`）**：字幕完整、无强视觉依赖的播客/访谈/口播课 → **0 帧极速纯文本总结**；
2. **知识图文（`knowledge`）**：科技/科普/新闻/评测/教程/游戏杂谈等有字幕且需参考画面的视频 → 优先用 B 站原生**雪碧图 + `pvdata` 二进制时间戳**实现零 ffmpeg 轻量看图；
3. **游戏实况（`gameplay`）**：实机对局/流程攻略/凹轴作业 → `1080P30` 分级取流 + 单次解码**顶底双区事件 HUD 时间带**（17% 顶栏技能横幅/BOSS 血量/倒计时 + 24% 底栏技能卡/费用）+ **UP 主置顶练度配装附图拼板**，按「画面可复核 / 观众提供 / 推断」三档证据还原操作轴；
4. **高能视觉（`visual_meme`）**：番剧/手书/MAD/预告片/无字幕或 AI 字幕被错配拦截的视频 → `720P30` 快解场景联表 + 弹幕/PBP 高能锚点。

无可用字幕时按需接入并发分块 ASR（支持真实分段时间戳）；全链路内置动态 `TimeBudget` 防超时与原文兜底降级，并支持 `tool` / `persona` / `brief` 三种交付风格与 4 个协作 LLM 工具（`bilibili_watch` / `bilibili_transcript` / `bilibili_frame` / `bilibili_up`）。

> **English abstract**: An AstrBot v2.0 plugin for Bilibili video understanding built on a clean 7-partition architecture (`bili`, `ingest`, `vision`, `profiles`, `engine`, `bot`, `web`). It classifies videos into 4 profiles (`speech`, `knowledge`, `gameplay`, `visual_meme`), combining zero-ffmpeg `videoshot` + binary `pvdata` previews, tiered DASH streaming (`1080P30` / `720P30`), single-pass top+bottom dual-band event HUD sheets for gameplay, pinned comment build-image boards, sponsor-segment skipping, AI subtitle trust & error-correction guidance, dynamic `TimeBudget` with transcript fallback, concurrent chunked ASR, and 4 LLM tools (`bilibili_watch`, `bilibili_transcript`, `bilibili_frame`, `bilibili_up`).

---

## 特性

- **四类内容画像精准分流（`core/profiles`）**：
  - `speech`（0 帧纯文本）、`knowledge`（字幕 + 雪碧图轻量看图）、`gameplay`（1080P30 + 顶底双带事件 HUD + 评论配装图）、`visual_meme`（720P30 快解 + 弹幕/PBP 锚点）；
  - 分类器自动剥离简介中的 `配队码：H4sI...` 分享串、识别杂谈/预告/评测/二创等负向词与高字速口播特征，彻底杜绝游戏杂谈和预告片被误判为游戏实况。
- **游戏顶底双区事件 HUD + 置顶配装附图（`core/vision`）**：
  - 单次 ffmpeg 三路输出同时产出 480P 场景图、**24% 底栏**（完整保留费用圆圈与技能卡）与 **17% 顶栏**（技能名横幅、BOSS 血条与游戏内倒计时），缓存版本 `HUD_CROP_VERSION=4` 并支持 3→2→1 路优雅降级；
  - `select_gameplay_event_frames()` 结合时间分桶与顶底 UI 变化峰值筛选关键操作帧，剔除加载与静止发呆帧；
  - 自动抓取 UP 主置顶与高赞大尺寸评论附图（过滤表情包并按 URL 去重），拼成 2×2 / 2×3 高清图板排在视觉证据最前，直接读取练度/配装/参数表。
- **零解码雪碧图 + `pvdata` 二进制时间戳**：`knowledge` 路线优先拉取 B 站原生 `videoshot` 与 `pvdata`（大端 `>H` 解析精确帧秒数 + 空白尾格回扫），零 ffmpeg 进程即可按提问/高能/章节锚点拼出轻量联表。
- **多源清洗、商单跳过与字幕可信度（`core/ingest`）**：
  - 合并官方章节（`view_points`）、简介、置顶与前 10 条非置顶评论野生目录，修复 `【00:51】` 括号残留并做 **3 秒邻近去重**；
  - 自动检测并跳过口播恰饭/商单广告区间（`is_sponsor_text` + `sponsor_ranges`），有效语速与覆盖率排除广告段；
  - 提取简介与置顶/热评中的关联参考 BV 号（`linked_bvids`）；
  - 区分「UP 主置顶说明/官方文字轴」与「评论区观众补充（B 档）」，置顶文本绝不重复误标成观众提供；非游戏视频启用严格文字轴门槛过滤 0 赞随机评论；
  - AI 字幕错配拦截（自动按 `tname` + `tags` 豁免音乐/舞蹈/翻唱/MV），可用 AI 字幕在提示词中附带同音/音译纠偏引导。
- **分级 DASH 取流与完整分区映射（`core/bili`）**：
  - 按 `StreamPurpose`（`SHARP_1080P30` / `FAST_720P` / `AUDIO_ONLY`）精准选档，避开高码率 60fps/4K 并正确适配竖屏分辨率；
  - 内置 `tid` / `tid_v2` 全量中文分区映射、线程安全可复用 `BiliClient`、强制 IPv4、5 跳 `b23.tv` 重定向、WBI 签名轮转、自动 `buvid`、412/429/`-352` 指数退避与 Cookie 健康检测，零重型第三方依赖。
- **并发分块 ASR 与领域隔离术语表**：长音频按 300 秒分块并发转录（最多 3 路并发），复用磁盘原文缓存；OpenAI 兼容引擎优先请求 `verbose_json` 保留真实分段时间戳（遇 400/422 自动回退）；支持小米 MiMo 与硅基流动 SenseVoiceSmall，蔚蓝档案专有术语表严格按领域隔离。
- **动态时间预算、Single-Flight 与原文兜底（`core/engine`）**：
  - `TimeBudget` 全程追踪耗时并动态限制子代理调用超时，避免碰撞 AstrBot 300s 硬超时；
  - 图片降级优先保留评论图板与 HUD 时间带；极端情况下所有子代理调用失败时自动退回结构化原文兜底摘要；Single-Flight 完整处理取消与异常清理。
- **4 个协作 LLM 工具 + 多视频会话对比 + `/看帧`**：
  - `bilibili_watch`（意图驱动观看与提问锚定）、`bilibili_transcript`（按 `{bvid}_{cid}` 隔离的多 P 原文检索）、`bilibili_frame`（1080P 单帧/区间连拍/区域放大/本地缓存直命中/直接发图）、`bilibili_up`（UP 主资料与近期投稿查询）；
  - 单会话 30 分钟记住最近 5 条视频，支持持续追问与双视频横向对比。
- **可视化设置页与扫码登录（`core/web` + `views/settings`）**：12 个 Web API 接口、26 项配置白名单校验、密钥显式清空、本地二维码渲染、保存后无缝热重载（含 `_orchestrator` / `_guard` / `_subagent` / `_transcripts`），无需重启。

---

## 工作原理

```
                       用户触发（斜杠指令 / @bot + 链接 + 提问 / 小程序卡片 / 引用回复）
                                          │
                                          ▼
┌──────────────────────────────────────────────────────────────────────────────┐
│ 1. 协议与采集层 (core/bili)                                                   │
│    • transport / auth / tid_map：线程安全复用、强制 IPv4、5 跳 b23 跳转、WBI  │
│      轮转、自动 buvid、412/-352 退避、本地扫码登录、tid/tid_v2 中文分区映射   │
│    • api / card / up：分级选流（1080P30 / 720P / 音频）、字幕+view_points、   │
│      pbp 曲线、videoshot+pvdata、含附图的分页评论、小程序卡片 ?p=N、UP 主查询 │
└──────────────────────────────────┬───────────────────────────────────────────┘
                                   ▼
┌──────────────────────────────────────────────────────────────────────────────┐
│ 2. 多源清洗与可信度层 (core/ingest)                                           │
│    • text：简介去广、括号残留修复目录、商单区间检测、字幕合并与有效语速统计   │
│    • heat：弹幕密度 + PBP 波峰双源融合（danmaku / pbp / merged）              │
│    • comments：置顶与高赞大图精选、关联 BV 号提取、去重/严格模式文字轴挖掘    │
│    • trust / asr：字幕错配拦截（含 tname 音乐舞蹈豁免）、MiMo/OpenAI ASR 清洗 │
└──────────────────────────────────┬───────────────────────────────────────────┘
                                   ▼
┌──────────────────────────────────────────────────────────────────────────────┐
│ 3. 四类画像分类与提示词层 (core/profiles)                                     │
│    ├─ GAMEPLAY    ：1080P30 + 顶底双区事件 HUD + 评论配装图板（15–40s）       │
│    ├─ KNOWLEDGE   ：字幕 + 零解码雪碧图/pvdata 轻量看图（5–12s）              │
│    ├─ SPEECH      ：字幕完整且无视觉依赖 → 0 帧纯文本极速总结（3–8s）         │
│    └─ VISUAL_MEME ：预告/手书/无字幕或错配剥离 → 720P30 快解+锚点（10–25s）   │
└──────────────────────────────────┬───────────────────────────────────────────┘
                                   ▼
┌──────────────────────────────────────────────────────────────────────────────┐
│ 4. 视觉采样与拼图 (core/vision) + 编排引擎 (core/engine) + 交付 (core/bot)    │
│    • videoshot / ffmpeg：pvdata 解包、单次 3 路解码（480P + 24%底 + 17%顶）   │
│    • gameplay_hud / compositor：事件帧筛选、双带 HUD 表、2×2/2×3 评论图板     │
│    • engine：TimeBudget 动态超时、Single-Flight、多视频记忆、原文兜底降级     │
│    • bot：指令 + 4 个 LLM 工具（watch / transcript / frame / up）+ 三风格交付 │
└──────────────────────────────────────────────────────────────────────────────┘
                                   ▲
                                   │  views/settings（设置页）→ register_web_api
                                   │  core/web：12 接口 / 26 配置 / 热重载 / 诊断
```

**统一数据契约**：全部 7 个子系统共享 [`core/models.py`](core/models.py) 中的强类型 dataclass 与枚举（`ContentCategory` → `CleanedVideoBundle` → `GatingPlan` → `EvidenceBundle` → `TimeBudget`），边界清晰，均可独立离线单测。

---

## 环境要求

| 项 | 要求 | 说明 |
| --- | --- | --- |
| AstrBot | `>=4.16,<5` | 核心功能在 **4.29.4** 实测通过；可视化设置页按 Plugin Views 文档实现，需要支持 `views/` 与 `register_web_api` 的版本 |
| Python | 3.10+ | 使用 AstrBot 自带运行环境即可 |
| 消息平台 | OneBot v11（`aiocqhttp`） | 依赖 QQ 小程序卡片/引用回复的解析 |
| 网络 | 可访问 B 站 API | 中国大陆网络通常无需代理 |
| ffmpeg | 可选（完整视觉与 ASR 必需） | 可装系统包，或用配置项指定绝对路径；`speech` 与 10 分钟内 `knowledge`（雪碧图）路线不依赖 ffmpeg |
| Pillow | `requirements.txt` 自动安装 | 用于场景联表 / 顶底双带 HUD / 评论配装图板合成（延迟导入，缺失时退回散帧） |
| qrcode | `requirements.txt` 自动安装 | 本地渲染登录二维码；缺失时设置页/指令只显示登录链接 |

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

容器内需要 ffmpeg 才能使用完整视觉/ASR 能力，可在镜像构建时安装，或改用宿主机的 ffmpeg 路径（通过 `ffmpeg_path` 配置项）。

### 安装后自检

插件加载成功时，日志会输出：

```text
[预知眼] 插件已加载 (版本 2.0.0)
```

同时 AstrBot 会注册四个 LLM 工具：

```text
Added llm tool: bilibili_watch
Added llm tool: bilibili_transcript
Added llm tool: bilibili_frame
Added llm tool: bilibili_up
```

在群内发送 `/bili状态`，应返回登录状态、ASR 引擎、交付风格与 FFmpeg 探测结果。
在 WebUI 插件详情页应能看到「设置」视图；打开后「概览」页会显示版本 `2.0.0`、运行状态与最近观看。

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
| `asr_provider` | 语音识别服务商 | string | `none` | `none` / `mimo` / `siliconflow`，仅在视频无可用字幕时触发。 |
| `mimo_api_key` | MiMo API Key | string | `""` | `asr_provider=mimo` 时必填。 |
| `siliconflow_api_key` | 硅基流动 API Key | string | `""` | `asr_provider=siliconflow` 时必填。 |
| `vision_provider_id` | 视觉子代理模型 ID | string | `""` | 留空跟随 **AstrBot 全局默认对话模型**（不是当前会话模型）；填写 Provider ID 可强制指定，例如 `xiaomi/mimo-v2.6-flash`。 |
| `gameplay_mode` | 游戏实况判定 | string | `auto` | `auto` 自动识别 / `on` 强制走 `gameplay` 顶底双带 HUD / `off` 关闭游戏分支。 |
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
| `hud_sheet_max` | HUD 时间带张数 | int | `6` | 游戏实况 HUD 时间带最多几张（双带每张 18 格事件帧 / 底栏每张 32 格）；张数越多覆盖越全，视觉 Token 越多。 |
| `keep_frame_dirs` | 帧缓存保留数 | int | `6` | 保留最近多少个视频的截图缓存。 |
| `transcript_ttl_hours` | 原文缓存小时 | int | `72` | 字幕/ASR 原文缓存保留时间，供 `bilibili_transcript` 二次查询。 |
| `delivery_style` | 回复交付风格 | string | `tool` | `tool` 客观结构化报告 / `persona` 跟随主模型人设 / `brief` 极简要点速览。 |
| `hybrid_visual_enabled` | 图文混合轻量看图 | bool | `true` | 开启后，科技/科普/评测/教程/杂谈等依赖画面的字幕视频走 `knowledge` 路线轻量看图（优先雪碧图）。 |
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
- 保存写入 AstrBot 的插件配置（`save_config_async`），并热重载 `AppConfig`、`MediaExtractor`、`_orchestrator`、`_guard`、`_subagent` 与原文缓存 TTL。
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
| `/看视频` | `bwatch` | 全员 | `/看视频 BV1xx411c7m9 02:30讲了啥` | 触发四类画像分析，可附带重点提问。 |
| `/看帧` | `bframe` | 全员 | `/看帧 02:30 [top\|bottom\|center\|left\|right]` | 从当前会话最近视频截取 1080P 关键帧并直接发图，可指定区域放大。 |
| `/看主页` | `bup` | 全员 | `/看主页 2` | 查询 UP 主等级、签名、粉丝数与近期投稿。 |
| `/bili状态` | `bili_status` | 全员 | `/bili状态` | 查看登录态、画质、ASR、交付风格、图文混合看图与 FFmpeg 状态。 |
| `/bili登录` | `bili_login` | 管理员 | `/bili登录` | 申请扫码登录二维码（180 秒有效），成功后解锁 1080P。 |
| `/bili注销` | `bili_logout` | 管理员 | `/bili注销` | 清除本地扫码凭据，回退游客态。 |

> 唤醒前缀以 AstrBot 全局配置为准（默认 `/`）。指令需在私聊或群内唤醒后发送。

### 四个协作 LLM 工具

主模型可根据用户意图直接按需调用以下 4 个工具，无需重复拉流：

| 工具名 | 用途 | 关键参数 |
| --- | --- | --- |
| `bilibili_watch` | 完整观看并提炼 B 站视频内容报告 | `bvid`（BV/av 号或链接）、`question`（可选重点提问与时间点） |
| `bilibili_transcript` | 按关键词或时间段检索当前会话/多 P 原文缓存 | `keyword`、`start`、`end`、`bvid`、`limit` |
| `bilibili_frame` | 按单时间点或时间区间精查 1080P 画面或直接发图 | `time_point`、`bvid`、`end_time`、`region`（`auto`/`none`/`top`/`bottom`/`center`/`left`/`right`）、`send_to_chat` |
| `bilibili_up` | 查询 B 站 UP 主资料、粉丝数、简介与近期投稿 | `query`（UID / 空间链接 / 昵称） |

### 四类内容画像与交付风格

| 画像（`ContentCategory`） | 典型视频 | 取流与画面策略 | 典型耗时 |
| --- | --- | --- | --- |
| `speech` | 纯口播、播客、访谈、纯讲授课程 | `AUDIO_ONLY`（仅需 ASR 时），**0 帧纯文本** | 3–8 秒 |
| `knowledge` | 科技资讯、代码演示、PPT、硬件评测、游戏杂谈 | 优先**零解码雪碧图 + `pvdata`**；超过 10 分钟自动扩至 12 帧并并发 720P Range-Seek 清晰帧增强 | 5–20 秒 |
| `gameplay` | 实机对局、总力战/深渊攻略、凹轴作业 | **`SHARP_1080P30`** + 顶底双区事件 HUD + UP 主置顶配装附图拼板 | 15–40 秒 |
| `visual_meme` | 番剧、手书、MAD、预告片、无字幕或字幕被剥离 | **`FAST_720P`** 快解场景联表 + 弹幕/PBP 高能锚点 | 10–25 秒 |

- **自然语言与卡片触发**：`@bot` + 链接 + 提问、QQ 小程序 Ark 卡片、引用回复卡片以及 `b23.tv` 短链均自动提取真实 BV 号并保留 `?p=N` 分 P 参数。
- **三种交付风格（`delivery_style`）**：`tool`（客观结构化 Markdown 报告，默认）/ `persona`（保留事实底线并由主模型按自身人设转述）/ `brief`（极简要点速览）。
- **自动附带关键帧（`send_keyframe_image`）**：开启后总结完自动发一张代表性关键帧图到群里（默认关闭）。
- **30 分钟多视频追问与横向对比**：单会话最多记住最近 5 条视频，可直接追问细节或问「这两个视频对比哪个更好」自动注入双视频摘要对比。

### 游戏实况、顶底双带 HUD 与置顶配装图

游戏实况视频会进入 `gameplay` 画像：

- **置顶/高赞配装图板**：若 UP 主在置顶评论（或高赞评论）附带了角色练度/配装/轴图截图，插件会自动下载并拼成高清 2×2 / 2×3 评论图板排在「图 1」，让视觉模型直接读取星级、专武、练度与参数，同时自动提取置顶中引用的参考 BV 号；
- **顶底双区事件 HUD**：单次 1080P30 解码同时裁切 **17% 顶栏**（技能名横幅、BOSS 血量、游戏内倒计时）与 **24% 底栏**（完整技能卡与费用数字圆圈），经 `select_gameplay_event_frames()` 筛掉加载/静止帧后拼成 3×6 双带时间带；
- **严格证据分级**：UP 主置顶官方说明与「评论区观众补充（B 档）」清晰隔离；提示词将结论强制分成**画面可复核 / 观众提供 / 推断**三档，读不清写「不可辨识」，不凭空编造采样间隔内的操作。

> 若 B 站 AI 字幕与标题/标签/评论专有名词零交集（典型是错配字幕），插件将其判为 `suspect` 拦截并降级视觉或 ASR 路径；音乐/舞蹈/翻唱/MV 分区与标签自动豁免拦截。

### 登录与画质

| 场景 | 画质 | 字幕/评论 |
| --- | --- | --- |
| 游客态 | 360P / 480P | 易触发 `-101`、`-352` 风控 |
| 扫码登录 / 已配 SESSDATA | 1080P（按画像分级选 `1080P30` 或 `720P`） | 稳定获取 CC/AI 字幕与评论附图 |

扫码流程：管理员发送 `/bili登录` → 手机 B 站 App 扫码确认 → 凭据写入 `<AstrBot>/data/plugin_data/astrbot_plugin_bilibili_watch/credentials.json` → 立即生效，无需重启。

二维码在**本地渲染**（`qrcode` 库，写入插件数据目录），含 `qrcode_key` 的登录链接不会发送给任何第三方服务；若环境未安装 `qrcode` 库，则退化为只发送文本链接。

> 建议使用**小号**登录。凭据以明文 JSON 保存在插件数据目录，请勿将 `data/` 提交到公开仓库。

---

## 测试

仓库提供模块化 v2.0 离线单测矩阵与在线联调脚本。**在线联调所需的 Key 一律通过环境变量传入，不得写入任何文件。**

### 离线测试（不联网、无需 Key）

```bash
python tests/test_bili.py         # Partition 1: B 站协议、WBI/buvid、412 退避、tid 映射、分级选流、评论附图、卡片/UP
python tests/test_ingest.py       # Partition 2: 括号目录修复、3s 去重、商单检测、置顶附图、严格文字轴、可信度、ASR 引擎
python tests/test_vision.py       # Partition 3: pvdata 雪碧图、顶底双带事件 HUD、3->2->1 降级、评论图板、缓存（需 Pillow）
python tests/test_profiles.py     # Partition 4: 四类内容画像分类（真实夹具回归）、双带/图板/商单/AI 纠偏提示词、降级选图
python tests/test_engine.py       # Partition 5: Guard、多视频会话、cid 原文缓存、TimeBudget 原文兜底、Single-Flight 编排
python tests/test_bot_main.py     # Partition 6: 指令、4 个 LLM 工具（含 bilibili_up）、事件钩子与瘦身 main.py 集成
python tests/test_web.py          # Partition 7: 26 项配置 4 处对齐、白名单校验、respect_empty_keys、缓存安全清理
python tests/test_web_api.py      # Partition 7: Web API 12 路由、v2.0 热重载（_orchestrator/_guard）、显式清空、扫码、任务保护
python tests/test_repo_hygiene.py # 版本一致性（main.py == metadata.yaml）、配置 schema、敏感文件拦截
```

> 离线单测通过 `tests/stub/astrbot` 注入最小 `astrbot.api.logger`；全仓库发布代码严禁导入 Python 内置 `logging`。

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
| `tests/test_bili.py` | 无 | `BiliTransport`、WBI/buvid、412/`-352` 退避、`b23.tv` 重定向、`tid_map`、`StreamPurpose` 分级选流、评论 `pictures`、卡片 `?p=N`、UP 查询 |
| `tests/test_ingest.py` | 无 | `】` 目录修复、3s 邻近去重、口播商单检测、弹幕/PBP 融合、置顶大图精选、关联 BV、严格文字轴、`tname` 音乐豁免、ASR `verbose_json` 与 BA 领域隔离 |
| `tests/test_vision.py` | Pillow | `pvdata` 二进制解包与空白尾回扫、`HUD_CROP_VERSION=4` 顶底双区裁切、`select_gameplay_event_frames`、双带 HUD 表、2×2/2×3 评论图板、缓存查找 |
| `tests/test_profiles.py` | 无 | 四类画像分类（真实视频夹具：`gameplay` / `knowledge` / `speech` / `visual_meme`）、提示词索引、AI 纠偏、商单跳过、图片降级保图板与 HUD |
| `tests/test_engine.py` | Pillow | `GuardManager`、`SessionStore` 5 视频对比、`TranscriptStore` `(bvid, cid)` 隔离、`SubagentRunner` 动态超时与原文兜底、`VideoOrchestrator` 端到端与 Single-Flight |
| `tests/test_bot_main.py` | 无（Pillow 可选） | 斜杠指令、4 个 LLM 工具（含 `bilibili_up`）、卡片/引用事件钩子、冷却/配额与 `main.py` 薄入口接线 |
| `tests/test_web.py` | 无 | 26 项字段 4 处对齐、白名单校验、`respect_empty_keys`、密钥脱敏、缓存安全清理与零 `logging` 校验 |
| `tests/test_web_api.py` | 无 | Web API 保存/v2.0 热重载/显式清空/扫码登录/缓存清理/`_guard.active_jobs` 任务保护 |
| `tests/test_repo_hygiene.py` | 无 | `PLUGIN_VERSION == metadata.yaml` 版本一致性、配置 schema 规范、敏感文件拦截 |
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

可以。把 `asr_provider` 设为 `mimo`（中文/方言）或 `siliconflow`（日语/韩语/多语言），并填写对应 Key，插件会在无可用字幕（或 AI 字幕疑似错配）时自动抽音轨并发分块转录（默认每块 5 分钟、单视频最长 30 分钟，且优先复用已有原文缓存）。

### Q4：提示找不到 ffmpeg？

```bash
# Ubuntu / Debian
sudo apt update && sudo apt install -y ffmpeg
# 或在配置项 ffmpeg_path 中填写绝对路径
```

完整视觉截帧、游戏双带 HUD 与 ASR 抽音轨依赖 ffmpeg；`speech` 纯文本路线与基于 B 站原生雪碧图的 `knowledge` 路线不依赖 ffmpeg。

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

这是四类内容画像与多级缓存的设计表现：纯口播视频（`speech`）走 0 帧纯文本路线，3–8 秒；科技/评测/科普/杂谈（`knowledge`）走零解码雪碧图轻量看图，约 5–12 秒；番剧/预告/无字幕视频（`visual_meme`）走 720P30 快解场景联表，10–25 秒；游戏实况（`gameplay`）走 1080P30 + 顶底双带事件 HUD + 置顶配装附图，约 15–40 秒。同一视频在报告缓存有效期内几乎秒回，重复观看也会复用 `{bvid}_{cid}` 帧缓存与原文缓存。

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

### 目录结构（v2.0 七分区架构）

```text
astrbot_plugin_bilibili_watch/
├── main.py                    # 薄入口胶水层（~250 行：初始化装配、指令/工具/事件注册）
├── metadata.yaml              # 插件元信息（名称、版本 2.0.0、平台支持）
├── _conf_schema.json          # WebUI 配置面板 schema（26 项）
├── config.example.json        # 独立配置文件模板
├── views/settings/            # 可视化设置页（index.html / app.js / style.css）
├── .astrbot-plugin/i18n/      # 视图标题与描述（zh-CN / en-US）
├── core/
│   ├── config.py              # 分层配置（WebUI > config.json > 环境变量）
│   ├── models.py              # 统一强类型数据契约（Enums / Raw / Cleaned / Plan / Budget）
│   ├── bili/                  # Partition 1: 协议与采集（transport / auth / tid_map / api / card / up）
│   ├── ingest/                # Partition 2: 多源清洗、热度、评论、可信度、ASR 与流水线
│   ├── vision/                # Partition 3: ffmpeg 3 路采样、pvdata 雪碧图、游戏双带 HUD、拼图与缓存
│   ├── profiles/              # Partition 4: 四类内容画像分类器、策略注册表与提示词引擎
│   ├── engine/                # Partition 5: 频控、多视频会话、分 P 原文、TimeBudget 子代理与主编排器
│   ├── bot/                   # Partition 6: 指令处理、4 个 LLM 工具、消息事件钩子与三风格交付
│   ├── web/                   # Partition 7: 设置页后端（12 个 Web API、字段规格、校验、缓存）
│   └── utils/                 # 时间点解析等零依赖工具
├── tests/
│   ├── test_bili.py           # Partition 1 离线单测
│   ├── test_ingest.py         # Partition 2 离线单测
│   ├── test_vision.py         # Partition 3 离线单测
│   ├── test_profiles.py       # Partition 4 离线单测
│   ├── test_engine.py         # Partition 5 离线单测
│   ├── test_bot_main.py       # Partition 6 离线单测
│   ├── test_web.py            # Partition 7 字段/校验/缓存离线单测
│   ├── test_web_api.py        # Partition 7 Web API 离线单测
│   ├── test_repo_hygiene.py   # 仓库版本一致性、配置 schema 与敏感文件检查
│   └── live/                  # 需要网络/Key 的在线联调脚本
└── .github/workflows/ci.yml   # 离线测试 CI
```

### 扩展指引

- **新增清洗或商单规则**：在 `core/ingest/` 增加纯函数并接入 `core/ingest/pipeline.py`，在 `tests/test_ingest.py` 补用例。
- **调整四类画像分类或新增画像**：在 `core/profiles/classifier.py` 调整特征评分，或在 `core/profiles/registry.py` / `prompts.py` 注册新画像，并在 `tests/test_profiles.py` 验证。
- **新增 ASR 引擎**：继承 `core/ingest/asr.py` 的 `BaseASREngine.transcribe`，在 `core/engine/orchestrator.py` 注册并在 `_conf_schema.json` 增加 `options`。
- **新增指令或 LLM 工具**：在 `core/bot/commands.py` 或 `core/bot/tools.py` 实现并在 `main.py` 挂载，在 `tests/test_bot_main.py` 补测试。
- **新增平台**：`metadata.yaml` 的 `support_platforms` 控制适配平台；新增平台需在 `core/bili/card.py` 补充消息卡片解析。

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
