"""v2.0 内容分类、分析档案策略与 Prompt 引擎统一导出。"""

from core.profiles.base import (
    BASE_CURVE,
    GAMEPLAY_FLOOR,
    AnalysisProfile,
    plan_frame_count,
    plan_frame_timestamps,
)
from core.profiles.classifier import (
    GAME_PARTITION_TIDS,
    KNOWLEDGE_TIDS,
    KNOWLEDGE_TNAMES,
    KNOWLEDGE_VISUAL_CUES_ZH,
    NON_GAMEPLAY_CUES_ASCII,
    NON_GAMEPLAY_CUES_ZH,
    POSITIVE_GAMEPLAY_ZH,
    classify_and_plan,
    collect_anchor_timestamps,
    extract_question_timestamps,
    has_knowledge_visual_cue,
    is_gameplay,
    score_gameplay,
)
from core.profiles.prompts import (
    GAMEPLAY_SYSTEM_PROMPT,
    KNOWLEDGE_SYSTEM_PROMPT,
    MAX_PROMPT_SUBTITLES,
    SPEECH_SYSTEM_PROMPT,
    VISUAL_MEME_SYSTEM_PROMPT,
    build_analysis_input,
    build_delivery_instruction,
    fallback_image_indices,
    normalize_quotes,
    pick_system_prompt,
)
from core.profiles.registry import (
    PROFILE_REGISTRY,
    GameplayProfile,
    GatingRouter,
    KnowledgeProfile,
    SpeechProfile,
    VisualMemeProfile,
    get_profile,
)

__all__ = [
    # base
    "BASE_CURVE",
    "GAMEPLAY_FLOOR",
    "AnalysisProfile",
    "plan_frame_count",
    "plan_frame_timestamps",
    # classifier
    "NON_GAMEPLAY_CUES_ZH",
    "NON_GAMEPLAY_CUES_ASCII",
    "POSITIVE_GAMEPLAY_ZH",
    "GAME_PARTITION_TIDS",
    "KNOWLEDGE_VISUAL_CUES_ZH",
    "KNOWLEDGE_TNAMES",
    "KNOWLEDGE_TIDS",
    "extract_question_timestamps",
    "score_gameplay",
    "is_gameplay",
    "has_knowledge_visual_cue",
    "collect_anchor_timestamps",
    "classify_and_plan",
    # registry
    "SpeechProfile",
    "KnowledgeProfile",
    "GameplayProfile",
    "VisualMemeProfile",
    "PROFILE_REGISTRY",
    "get_profile",
    "GatingRouter",
    # prompts
    "MAX_PROMPT_SUBTITLES",
    "SPEECH_SYSTEM_PROMPT",
    "KNOWLEDGE_SYSTEM_PROMPT",
    "GAMEPLAY_SYSTEM_PROMPT",
    "VISUAL_MEME_SYSTEM_PROMPT",
    "normalize_quotes",
    "pick_system_prompt",
    "fallback_image_indices",
    "build_analysis_input",
    "build_delivery_instruction",
]
