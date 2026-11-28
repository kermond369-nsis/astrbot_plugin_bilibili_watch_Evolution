"""v2.0 内容分析档案注册表与 GatingRouter 门面。"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Sequence

from core.models import (
    CleanedVideoBundle,
    ContentCategory,
    GatingPlan,
    ProcessingMode,
    StreamPurpose,
)
from core.profiles.base import AnalysisProfile, plan_frame_count, plan_frame_timestamps
from core.profiles.classifier import classify_and_plan
from core.profiles.prompts import (
    GAMEPLAY_SYSTEM_PROMPT,
    KNOWLEDGE_SYSTEM_PROMPT,
    SPEECH_SYSTEM_PROMPT,
    VISUAL_MEME_SYSTEM_PROMPT,
)


@dataclass(frozen=True)
class SpeechProfile(AnalysisProfile):
    """纯口播/播客/访谈档案：0 帧纯文本极速总结。"""

    category: ContentCategory = ContentCategory.SPEECH
    system_prompt_type: str = "speech"

    def build_plan(
        self,
        bundle: CleanedVideoBundle,
        *,
        hud_max_sheets: int = 6,
        question: str = "",
        question_timestamps: Sequence[float] = (),
        anchor_timestamps: Sequence[float] = (),
        reason: str = "",
    ) -> GatingPlan:
        return GatingPlan(
            mode=ProcessingMode.TEXT_OUTLINE,
            reason=reason or "纯口播/字幕丰富且无强视觉依赖，走 SPEECH 纯文本 0 帧极速总结",
            category=self.category,
            stream_purpose=StreamPurpose.AUDIO_ONLY,
            need_frames=False,
            target_frame_count=0,
            target_frame_timestamps=[],
            system_prompt_type=self.system_prompt_type,
            gameplay=False,
            need_hud=False,
            need_dual_hud=False,
            hud_max_sheets=0,
            include_comment_images=False,
            max_comment_images=0,
            prefer_videoshot=False,
            anchor_timestamps=list(anchor_timestamps),
        )

    def system_prompt(self) -> str:
        return SPEECH_SYSTEM_PROMPT


@dataclass(frozen=True)
class KnowledgeProfile(AnalysisProfile):
    """科技/科普/新闻/教程/评测/游戏杂谈档案：videoshot + 字幕图文混合。"""

    category: ContentCategory = ContentCategory.KNOWLEDGE
    system_prompt_type: str = "knowledge"
    default_frame_count: int = 6

    def build_plan(
        self,
        bundle: CleanedVideoBundle,
        *,
        hud_max_sheets: int = 6,
        question: str = "",
        question_timestamps: Sequence[float] = (),
        anchor_timestamps: Sequence[float] = (),
        reason: str = "",
    ) -> GatingPlan:
        duration = max(1, int(bundle.meta.duration or 0))
        count = max(1, int(self.default_frame_count))
        timestamps = plan_frame_timestamps(duration, count, anchor_timestamps, question_timestamps)
        return GatingPlan(
            mode=ProcessingMode.HYBRID,
            reason=reason or "字幕丰富且命中知识/视觉线索，启用 KNOWLEDGE 图文混合轻量看图",
            category=self.category,
            stream_purpose=StreamPurpose.FAST_720P,
            need_frames=True,
            target_frame_count=count,
            target_frame_timestamps=timestamps,
            system_prompt_type=self.system_prompt_type,
            gameplay=False,
            need_hud=False,
            need_dual_hud=False,
            hud_max_sheets=0,
            include_comment_images=bool(bundle.comment_images),
            max_comment_images=6,
            prefer_videoshot=True,
            anchor_timestamps=list(anchor_timestamps),
        )

    def system_prompt(self) -> str:
        return KNOWLEDGE_SYSTEM_PROMPT


@dataclass(frozen=True)
class GameplayProfile(AnalysisProfile):
    """实机对局/流程攻略/凹轴档案：1080P30 + 上下双区 HUD + 评论附图。"""

    category: ContentCategory = ContentCategory.GAMEPLAY
    system_prompt_type: str = "gameplay"

    def build_plan(
        self,
        bundle: CleanedVideoBundle,
        *,
        hud_max_sheets: int = 6,
        question: str = "",
        question_timestamps: Sequence[float] = (),
        anchor_timestamps: Sequence[float] = (),
        reason: str = "",
    ) -> GatingPlan:
        duration = max(1, int(bundle.meta.duration or 0))
        count = plan_frame_count(
            duration,
            bundle.total_subtitle_words,
            bundle.has_outline,
            gameplay=True,
        )
        timestamps = plan_frame_timestamps(duration, count, anchor_timestamps, question_timestamps)
        sheets = max(1, min(12, int(hud_max_sheets or 6)))
        return GatingPlan(
            mode=ProcessingMode.VISUAL_MEME,
            reason=reason or f"游戏实况/流程攻略，启用 1080P30 {count} 帧场景 + 双区 HUD（上限 {sheets} 张）+ 评论附图",
            category=self.category,
            stream_purpose=StreamPurpose.SHARP_1080P30,
            need_frames=True,
            target_frame_count=count,
            target_frame_timestamps=timestamps,
            system_prompt_type=self.system_prompt_type,
            gameplay=True,
            need_hud=True,
            need_dual_hud=True,
            hud_max_sheets=sheets,
            include_comment_images=True,
            max_comment_images=6,
            prefer_videoshot=False,
            anchor_timestamps=list(anchor_timestamps),
        )

    def system_prompt(self) -> str:
        return GAMEPLAY_SYSTEM_PROMPT


@dataclass(frozen=True)
class VisualMemeProfile(AnalysisProfile):
    """番剧/手书/MAD/预告/无字幕视觉档案：720P 快解 + 弹幕/PBP 锚点。"""

    category: ContentCategory = ContentCategory.VISUAL_MEME
    system_prompt_type: str = "visual_meme"
    default_frame_count: int = 8

    def build_plan(
        self,
        bundle: CleanedVideoBundle,
        *,
        hud_max_sheets: int = 6,
        question: str = "",
        question_timestamps: Sequence[float] = (),
        anchor_timestamps: Sequence[float] = (),
        reason: str = "",
    ) -> GatingPlan:
        duration = max(1, int(bundle.meta.duration or 0))
        count = max(
            int(self.default_frame_count),
            plan_frame_count(duration, bundle.total_subtitle_words, bundle.has_outline),
        )
        timestamps = plan_frame_timestamps(duration, count, anchor_timestamps, question_timestamps)
        target_count = count if duration > 5 else max(1, len(timestamps))
        return GatingPlan(
            mode=ProcessingMode.VISUAL_MEME,
            reason=reason or f"低/无字幕或高能视觉内容，启用 VISUAL_MEME 720P 抽帧（{target_count} 帧）",
            category=self.category,
            stream_purpose=StreamPurpose.FAST_720P,
            need_frames=True,
            target_frame_count=target_count,
            target_frame_timestamps=timestamps,
            system_prompt_type=self.system_prompt_type,
            gameplay=False,
            need_hud=False,
            need_dual_hud=False,
            hud_max_sheets=0,
            include_comment_images=bool(bundle.comment_images),
            max_comment_images=6,
            prefer_videoshot=False,
            anchor_timestamps=list(anchor_timestamps),
        )

    def system_prompt(self) -> str:
        return VISUAL_MEME_SYSTEM_PROMPT


PROFILE_REGISTRY: dict[ContentCategory, AnalysisProfile] = {
    ContentCategory.SPEECH: SpeechProfile(),
    ContentCategory.KNOWLEDGE: KnowledgeProfile(),
    ContentCategory.GAMEPLAY: GameplayProfile(),
    ContentCategory.VISUAL_MEME: VisualMemeProfile(),
}


def get_profile(category: ContentCategory | str) -> AnalysisProfile:
    """按 ContentCategory 或其字符串值获取对应档案实例。"""
    if isinstance(category, ContentCategory):
        return PROFILE_REGISTRY[category]
    key = (str(category) or "").strip().lower()
    for cat, profile in PROFILE_REGISTRY.items():
        if cat.value == key:
            return profile
    return PROFILE_REGISTRY[ContentCategory.VISUAL_MEME]


class GatingRouter:
    """门控路由门面：封装 classify_and_plan 与档案查询。"""

    def __init__(
        self,
        min_words_per_minute_for_text: int = 90,
        meme_danmaku_peaks_threshold: int = 2,
        default_meme_frame_count: int = 8,
    ) -> None:
        self.min_wpm_text = int(min_words_per_minute_for_text)
        self.meme_dm_threshold = int(meme_danmaku_peaks_threshold)
        self.default_meme_frame_count = int(default_meme_frame_count)

    def decide(
        self,
        bundle: CleanedVideoBundle,
        hud_max_sheets: int = 6,
        *,
        question: str = "",
        hybrid_enabled: bool = True,
        gameplay_mode: str = "auto",
    ) -> GatingPlan:
        return classify_and_plan(
            bundle,
            hud_max_sheets=hud_max_sheets,
            question=question,
            hybrid_enabled=hybrid_enabled,
            gameplay_mode=gameplay_mode,
            min_wpm_text=self.min_wpm_text,
            default_meme_frame_count=self.default_meme_frame_count,
        )

    def profile_for(self, plan_or_category: GatingPlan | ContentCategory | str) -> AnalysisProfile:
        if isinstance(plan_or_category, GatingPlan):
            return get_profile(plan_or_category.category)
        return get_profile(plan_or_category)


__all__ = [
    "SpeechProfile",
    "KnowledgeProfile",
    "GameplayProfile",
    "VisualMemeProfile",
    "PROFILE_REGISTRY",
    "get_profile",
    "GatingRouter",
]
