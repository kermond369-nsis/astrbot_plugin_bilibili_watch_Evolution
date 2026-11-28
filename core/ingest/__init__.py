"""v2.0 多源数据清洗、热度、评论、可信度与 ASR 子系统（core.ingest）。"""

from __future__ import annotations

from core.ingest.asr import (
    ANIME_GLOSSARY_REPLACEMENTS,
    ASR_HALLUCINATIONS,
    BA_DOMAIN_CUES,
    BA_GLOSSARY_REPLACEMENTS,
    ASRResult,
    BaseASREngine,
    MimoASREngine,
    OpenAICompatibleASREngine,
    clean_asr_transcript,
    convert_asr_segments_to_subtitles,
    convert_asr_text_to_subtitles,
)
from core.ingest.comments import (
    clean_comments,
    extract_linked_bvids,
    mine_axis_comments,
    select_comment_images,
)
from core.ingest.heat import (
    analyze_danmaku_peaks,
    analyze_pbp_peaks,
    filter_raw_danmaku,
    merge_heat_peaks,
)
from core.ingest.pipeline import merge_outline_items, run_ingest_pipeline
from core.ingest.text import (
    clean_and_merge_subtitles,
    clean_description,
    extract_timeline_outlines,
    is_sponsor_text,
    merge_subtitle_paragraphs,
    parse_timestamp_to_seconds,
)
from core.ingest.trust import (
    assess_subtitle_trust,
    extract_entities,
    summarize_comment_entities,
)

__all__ = [
    # text
    "parse_timestamp_to_seconds",
    "clean_description",
    "extract_timeline_outlines",
    "is_sponsor_text",
    "clean_and_merge_subtitles",
    "merge_subtitle_paragraphs",
    # heat
    "filter_raw_danmaku",
    "analyze_danmaku_peaks",
    "analyze_pbp_peaks",
    "merge_heat_peaks",
    # comments
    "clean_comments",
    "select_comment_images",
    "extract_linked_bvids",
    "mine_axis_comments",
    # trust
    "extract_entities",
    "assess_subtitle_trust",
    "summarize_comment_entities",
    # asr
    "ASRResult",
    "BaseASREngine",
    "MimoASREngine",
    "OpenAICompatibleASREngine",
    "ASR_HALLUCINATIONS",
    "BA_DOMAIN_CUES",
    "BA_GLOSSARY_REPLACEMENTS",
    "ANIME_GLOSSARY_REPLACEMENTS",
    "clean_asr_transcript",
    "convert_asr_text_to_subtitles",
    "convert_asr_segments_to_subtitles",
    # pipeline
    "merge_outline_items",
    "run_ingest_pipeline",
]
