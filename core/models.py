"""v2.0 统一核心数据契约（Data Contracts）。

为全部 7 个子系统（bili / ingest / vision / profiles / engine / bot / web）
提供单一、无歧义、向后兼容的强类型模型定义，覆盖原始采集、清洗提炼、
分类门控、视觉证据编排与端到端时间预算全生命周期。
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field, replace
from enum import Enum
from pathlib import Path
from typing import Any


# =====================================================================
# 0. 核心枚举 (Enums)
# =====================================================================


class ContentCategory(str, Enum):
    """v2.0 内容大类（决定取流、抽帧、HUD 与 Prompt 档案）。"""

    SPEECH = "speech"            # 纯口播/播客/访谈 -> 0 帧极速纯文本
    KNOWLEDGE = "knowledge"      # 科技/科普/新闻/教程/评测/游戏杂谈 -> videoshot+pvdata + 字幕
    GAMEPLAY = "gameplay"        # 实机对局/流程攻略/凹轴 -> 1080P30 + 上下双区事件 HUD + 评论配装图
    VISUAL_MEME = "visual_meme"  # 番剧/手书/MAD/预告/无字幕高能视觉 -> 720P30 快解 + 弹幕/PBP 锚点


class ProcessingMode(str, Enum):
    """门控决策的处理模式（保持 v1 兼容）。"""

    TEXT_OUTLINE = "text_outline"  # 教程/攻略/口播向：字幕与目录主导，纯文本极速总结
    VISUAL_MEME = "visual_meme"    # 二次元/梗向/游戏实况：画面与弹幕/HUD 主导，视觉子代理深度观察
    HYBRID = "hybrid"              # 综合/图文知识向：文本为主 + 轻量视觉证据交叉印证


class StreamPurpose(str, Enum):
    """取流策略目标（用于 playurl DASH 流精准选档）。"""

    SHARP_1080P30 = "sharp_1080p30"  # 游戏 HUD 与 1080P 局部放大：优先 1080P <=30fps 低码率 AVC，避开 60fps/4K
    FAST_720P = "fast_720p"          # 非 HUD 场景联表：优先 720P/480P <=30fps 低码率 AVC，极速解码
    AUDIO_ONLY = "audio_only"        # 仅抽音频轨供 ASR 转录


# =====================================================================
# 1. 原始采集层数据模型 (Raw Acquisition)
# =====================================================================


@dataclass
class CommentImage:
    """评论区附带图片（如 UP 主置顶配装表/轴图或高赞实测截图）。"""

    url: str
    width: int = 0
    height: int = 0
    author: str = ""
    pinned: bool = False
    like: int = 0
    local_path: Path | None = None


@dataclass
class RawVideoMeta:
    """原始视频元信息。"""

    bvid: str
    aid: int
    cid: int
    title: str
    desc: str
    up_name: str
    up_uid: int
    duration: int  # 秒
    pubdate: int   # Unix 时间戳
    page: int = 1
    page_count: int = 1
    # 分区与标签（用于内容分类、游戏实况识别、字幕可信度交叉校验）
    tid: int = 0
    tid_v2: int = 0
    tname: str = ""
    tags: list[str] = field(default_factory=list)
    # 统计数据
    views: int = 0
    danmaku: int = 0
    replies: int = 0
    likes: int = 0
    coins: int = 0
    favorites: int = 0
    shares: int = 0
    cover_url: str = ""
    pages: list[dict[str, Any]] = field(default_factory=list)


@dataclass
class RawComment:
    """原始评论数据。"""

    uname: str
    content: str
    like: int
    pinned: bool = False
    replies: list[str] = field(default_factory=list)
    pictures: list[CommentImage] = field(default_factory=list)


@dataclass
class RawSubtitleItem:
    """原始单条字幕。"""

    start: float  # 秒
    end: float    # 秒
    content: str


@dataclass
class SubtitleTrack:
    """一次字幕抓取的完整结果（含来源，便于判断可信度）。"""

    items: list[RawSubtitleItem] = field(default_factory=list)
    source: str = "none"  # official | ai | asr | none
    lang: str = ""
    lang_doc: str = ""
    error: str = ""

    @property
    def is_ai(self) -> bool:
        return self.source == "ai"

    @property
    def ok(self) -> bool:
        return bool(self.items)


@dataclass
class SubtitleTrust:
    """字幕可信度评估结果。"""

    level: str = "none"  # official | ok | weak | suspect | none
    reasons: list[str] = field(default_factory=list)
    entity_hits: list[str] = field(default_factory=list)

    @property
    def usable(self) -> bool:
        return self.level in ("official", "ok", "weak")

    def note(self) -> str:
        return "；".join(self.reasons) if self.reasons else "无额外说明"


@dataclass
class RawDanmakuItem:
    """原始单条弹幕。"""

    time_point: float  # 出现时间点（秒）
    text: str          # 弹幕内容


@dataclass
class StreamInfo:
    """一次 playurl 解析结果。"""

    video_url: str | None = None
    audio_url: str | None = None
    width: int = 0
    height: int = 0
    fps: float = 0.0
    quality: int = 0
    bandwidth: int = 0
    codecid: int = 0

    @property
    def ok(self) -> bool:
        return bool(self.video_url)


@dataclass
class VideoShot:
    """B 站原生进度条预览雪碧图（videoshot）索引。"""

    images: list[str] = field(default_factory=list)
    index: list[int] = field(default_factory=list)
    pvdata_url: str = ""
    img_x_len: int = 10
    img_y_len: int = 10
    img_x_size: int = 160
    img_y_size: int = 90

    @property
    def ok(self) -> bool:
        return bool(self.images) and self.img_x_len > 0 and self.img_y_len > 0


# =====================================================================
# 2. 清洗与特征提炼层数据模型 (Ingest & Cleaned)
# =====================================================================


@dataclass
class CleanedOutlineItem:
    """从官方章节、简介或评论中解析出的时间戳目录点（如 01:23 装备推荐）。"""

    seconds: float
    title: str
    source: str = "wild"  # official | desc | pinned | comment | wild


@dataclass
class CleanedSubtitleParagraph:
    """清洗合并后的连贯字幕段落。"""

    start_seconds: float
    end_seconds: float
    text: str
    density_score: float = 1.0  # 信息密度评分（高频词、转折词、疑问句等）
    is_sponsor: bool = False    # 是否命中口播恰饭/广告区间


@dataclass
class HighEnergyPoint:
    """弹幕或高能进度条（PBP）波峰点。"""

    time_point: float                                      # 高能中心时间（秒）
    intensity: float                                       # 爆发热度指数 (相对基线)
    top_keywords: list[str] = field(default_factory=list)  # 该时间段核心梗词/情绪词
    source: str = "danmaku"                                # danmaku | pbp | merged


@dataclass
class CommentEvidence:
    """评论区里值得直接交给分析模型的原文证据。"""

    uname: str
    like: int
    content: str
    reason: str = ""  # 命中原因：文字轴 / 时间戳 / 数据密度
    is_up: bool = False


@dataclass
class CleanedVideoBundle:
    """标准化清洗后交付给分类器、档案与分析引擎的纯净数据集。"""

    meta: RawVideoMeta
    clean_desc: str                               # 剥离广告/引流后的核心简介
    timestamps_outline: list[CleanedOutlineItem]  # 提取到的视频目录结构
    subtitles: list[CleanedSubtitleParagraph]     # 清洗合并后的字幕段落
    pinned_comment: RawComment | None             # UP 主置顶评论（含补充说明/配装表）
    curated_comments: list[str]                   # 精选代表性观众观点（去广、去复读）
    high_energy_points: list[HighEnergyPoint]     # 提纯后的弹幕/PBP 高能点与梗词云

    # 辅助统计指标（供分类与门控路由使用）
    subtitle_coverage_ratio: float = 0.0          # 字幕覆盖视频时长的比例 (0.0~1.0)
    has_outline: bool = False                     # 是否成功提取到了结构化时间戳目录
    total_subtitle_words: int = 0                 # 字幕总有效字数

    # 证据可信度与高信息原文
    subtitle_track: SubtitleTrack | None = None
    subtitle_trust: SubtitleTrust | None = None
    axis_comments: list[CommentEvidence] = field(default_factory=list)
    gameplay: bool = False                        # 是否判定为游戏实况/攻略
    official_chapters: list[CleanedOutlineItem] = field(default_factory=list)
    pbp_peaks: list[HighEnergyPoint] = field(default_factory=list)

    # v2.0 扩展信号
    comment_images: list[CommentImage] = field(default_factory=list)        # 精选置顶/高赞评论附带图
    sponsor_ranges: list[tuple[float, float]] = field(default_factory=list) # 识别到的口播广告起止秒数
    linked_bvids: list[str] = field(default_factory=list)                   # 简介/置顶提及的关联参考 BV 号
    words_per_minute: float = 0.0                                           # 有效字幕语速（字/分）


# =====================================================================
# 3. 分类、档案执行计划、视觉证据与预算模型 (Profiles / Vision / Budget)
# =====================================================================


@dataclass
class GatingPlan:
    """分类器与内容档案生成的统一执行计划。"""

    mode: ProcessingMode
    reason: str
    category: ContentCategory = ContentCategory.VISUAL_MEME
    stream_purpose: StreamPurpose = StreamPurpose.FAST_720P
    need_frames: bool = True
    target_frame_count: int = 0
    target_frame_timestamps: list[float] = field(default_factory=list)
    system_prompt_type: str = "default"
    # 游戏实况：额外生成底栏或上下双区 HUD 时间带，并可附带评论配装/轴图
    gameplay: bool = False
    need_hud: bool = False
    need_dual_hud: bool = False  # 顶部横幅/血条/倒计时 + 底部 24% 技能卡栏
    hud_max_sheets: int = 6
    include_comment_images: bool = False
    max_comment_images: int = 6
    prefer_videoshot: bool = False
    anchor_timestamps: list[float] = field(default_factory=list)


@dataclass
class SheetInfo:
    """一张视觉证据图在本次请求里的序号、类型与时间范围。"""

    index: int              # 图像序号（从 1 开始，含场景联表、HUD 时间带、评论图板）
    kind: str               # scene | hud | dual_hud | comment_board
    start: float = 0.0
    end: float = 0.0
    cells: int = 0
    interval: float = 0.0
    sheet_no: int = 1       # 同类图中的第几张
    label: str = ""         # 可选说明标签（如评论图板来源）


@dataclass
class EvidenceBundle:
    """交给分析模型的图像证据清单与采样说明。"""

    sheets: list[SheetInfo] = field(default_factory=list)
    frame_times: list[float] = field(default_factory=list)
    hud_interval: float = 0.0
    sample_note: str = ""
    comment_image_count: int = 0

    def scene_sheets(self) -> list[SheetInfo]:
        return [s for s in self.sheets if s.kind == "scene"]

    def hud_sheets(self) -> list[SheetInfo]:
        return [s for s in self.sheets if s.kind in ("hud", "dual_hud")]

    def comment_boards(self) -> list[SheetInfo]:
        return [s for s in self.sheets if s.kind == "comment_board"]

    def subset(self, indices: set[int]) -> EvidenceBundle:
        """按原图序号裁剪证据清单，并重新编号以匹配实际发送的图片顺序。"""
        kept = sorted(
            (s for s in self.sheets if s.index in indices),
            key=lambda s: s.index,
        )
        mapping = {sheet.index: pos for pos, sheet in enumerate(kept, start=1)}
        new_sheets: list[SheetInfo] = []
        counters: dict[str, int] = {}
        for sheet in kept:
            bucket = "hud" if sheet.kind in ("hud", "dual_hud") else sheet.kind
            counters[bucket] = counters.get(bucket, 0) + 1
            new_sheets.append(
                replace(
                    sheet,
                    index=mapping[sheet.index],
                    sheet_no=counters[bucket],
                )
            )

        scene_ranges = [
            (s.start, s.end) for s in new_sheets if s.kind == "scene"
        ]
        frame_times = (
            [
                t
                for t in self.frame_times
                if any(start - 0.5 <= t <= end + 0.5 for start, end in scene_ranges)
            ]
            if scene_ranges
            else []
        )

        orig_boards = self.comment_boards()
        kept_boards = [s for s in new_sheets if s.kind == "comment_board"]
        if not orig_boards or len(kept_boards) == len(orig_boards):
            kept_comment_images = self.comment_image_count
        elif not kept_boards:
            kept_comment_images = 0
        else:
            cells_sum = sum(max(0, s.cells) for s in kept_boards)
            kept_comment_images = cells_sum if cells_sum > 0 else len(kept_boards)

        note = self.sample_note
        if len(new_sheets) < len(self.sheets):
            suffix = f"本次为降级请求，仅附 {len(new_sheets)}/{len(self.sheets)} 张图"
            note = f"{note}；{suffix}" if note else suffix

        return EvidenceBundle(
            sheets=new_sheets,
            frame_times=frame_times,
            hud_interval=self.hud_interval,
            sample_note=note,
            comment_image_count=kept_comment_images,
        )


@dataclass
class Sample:
    """单个采样时间点对应的本地图像路径。"""

    index: int
    time: float
    thumb: Path | None = None
    hud: Path | None = None
    hud_top: Path | None = None


@dataclass
class SamplingResult:
    """视频采样（ffmpeg / videoshot / 缓存）统一返回结果。"""

    thumbs: list[Sample] = field(default_factory=list)
    huds: list[Sample] = field(default_factory=list)
    thumb_fps: float = 1.0
    hud_interval: float = 0.0
    duration: float = 0.0
    error: str = ""
    source: str = "ffmpeg"  # ffmpeg | videoshot | cache

    @property
    def ok(self) -> bool:
        return bool(self.thumbs or self.huds)

    @property
    def thumb_count(self) -> int:
        return len(self.thumbs)

    @property
    def hud_count(self) -> int:
        return len(self.huds)


@dataclass
class TimeBudget:
    """轻量端到端时间预算追踪器（基于 monotonic 时钟）。"""

    started: float = field(default_factory=time.monotonic)
    total_seconds: float = 240.0
    reserve_seconds: float = 15.0

    def elapsed(self) -> float:
        """返回已消耗秒数（非负）。"""
        return max(0.0, time.monotonic() - self.started)

    def remaining(self) -> float:
        """返回总剩余预算秒数（非负）。"""
        return max(0.0, float(self.total_seconds) - self.elapsed())

    def subagent_timeout(self, min_s: float = 20.0, max_s: float = 120.0) -> float:
        """计算分配给子代理单次调用的超时秒数（预留 reserve_seconds 给主模型交付）。"""
        available = self.remaining() - max(0.0, float(self.reserve_seconds))
        lo = max(1.0, float(min_s))
        hi = max(lo, float(max_s))
        return round(max(lo, min(hi, available)), 2)


__all__ = [
    # Enums
    "ContentCategory",
    "ProcessingMode",
    "StreamPurpose",
    # Raw acquisition
    "CommentImage",
    "RawVideoMeta",
    "RawComment",
    "RawSubtitleItem",
    "SubtitleTrack",
    "SubtitleTrust",
    "RawDanmakuItem",
    "StreamInfo",
    "VideoShot",
    # Ingest / Cleaned
    "CleanedOutlineItem",
    "CleanedSubtitleParagraph",
    "HighEnergyPoint",
    "CommentEvidence",
    "CleanedVideoBundle",
    # Profiles / Vision / Budget
    "GatingPlan",
    "SheetInfo",
    "EvidenceBundle",
    "Sample",
    "SamplingResult",
    "TimeBudget",
]
