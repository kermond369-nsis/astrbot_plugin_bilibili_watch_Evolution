"""多源信息提纯与清洗流水线编排器（Ingest Pipeline）。

将视频元信息、字幕、评论、弹幕、官方章节与高能进度条统一清洗提炼为 `CleanedVideoBundle`，
供下游 `core/profiles`（分类与提示词）及 `core/vision` / `core/engine` 消费。
"""

from __future__ import annotations

import math
from typing import Sequence

from core.ingest.comments import (
    clean_comments,
    extract_linked_bvids,
    mine_axis_comments,
    select_comment_images,
)
from core.ingest.heat import (
    analyze_danmaku_peaks,
    analyze_pbp_peaks,
    merge_heat_peaks,
)
from core.ingest.text import (
    clean_and_merge_subtitles,
    clean_description,
    extract_timeline_outlines,
)
from core.ingest.trust import assess_subtitle_trust, extract_entities
from core.models import (
    CleanedOutlineItem,
    CleanedVideoBundle,
    RawComment,
    RawDanmakuItem,
    RawSubtitleItem,
    RawVideoMeta,
    SubtitleTrack,
)


def _parse_official_chapters(
    view_points: Sequence[dict] | None,
) -> list[CleanedOutlineItem]:
    """解析 B 站播放器原生官方章节（view_points）。"""
    if not view_points:
        return []

    chapters: list[CleanedOutlineItem] = []
    seen: set[float] = set()
    for vp in view_points:
        if not isinstance(vp, dict):
            continue
        title = str(vp.get("content") or "").strip()
        if not title:
            continue
        raw_from = vp.get("from")
        if raw_from is None:
            continue
        try:
            sec = round(float(raw_from), 2)
        except (TypeError, ValueError):
            continue
        if not math.isfinite(sec) or sec < 0.0 or sec in seen:
            continue
        seen.add(sec)
        chapters.append(CleanedOutlineItem(seconds=sec, title=title, source="official"))

    chapters.sort(key=lambda item: item.seconds)
    return chapters


def merge_outline_items(
    candidates: Sequence[CleanedOutlineItem],
    proximity_seconds: float = 3.0,
) -> list[CleanedOutlineItem]:
    """按候选优先级合并时间戳目录，并在 `proximity_seconds`（默认 3 秒）内邻近去重。"""
    merged: list[CleanedOutlineItem] = []
    for item in candidates:
        if any(
            abs(item.seconds - existing.seconds) <= proximity_seconds
            for existing in merged
        ):
            continue
        merged.append(item)
    merged.sort(key=lambda x: x.seconds)
    return merged


def run_ingest_pipeline(
    meta: RawVideoMeta,
    raw_subtitles: Sequence[RawSubtitleItem],
    raw_comments: Sequence[RawComment],
    raw_danmaku: Sequence[RawDanmakuItem],
    subtitle_track: SubtitleTrack | None = None,
    *,
    view_points: Sequence[dict] | None = None,
    pbp_data: dict | None = None,
    extra_text: str = "",
    is_gameplay_hint: bool | None = None,
) -> CleanedVideoBundle:
    """运行 v2.0 多源数据清洗与特征提炼流水线。"""
    del extra_text  # 保留接口参数位供上游统一透传

    # 0. 字幕来源对齐与可信度校验（错配 AI 字幕不进入事实材料）
    effective_raw_subtitles = list(raw_subtitles)
    track = subtitle_track
    if not effective_raw_subtitles and track is not None and track.items:
        effective_raw_subtitles = list(track.items)
    if track is None and effective_raw_subtitles:
        track = SubtitleTrack(items=effective_raw_subtitles, source="official")
    elif track is not None and not track.items and effective_raw_subtitles:
        track = SubtitleTrack(
            items=effective_raw_subtitles,
            source=track.source,
            lang=track.lang,
            lang_doc=track.lang_doc,
            error=track.error,
        )

    trust = assess_subtitle_trust(track, meta, raw_comments)
    usable_subtitles = effective_raw_subtitles if trust.usable else []

    # 1. 简介清洗
    clean_desc = clean_description(meta.desc)

    # 2. 评论清洗、高价值附带图精选与关联 BV 号提取
    pinned_comment, curated_comments = clean_comments(raw_comments, max_count=12)
    comment_images = select_comment_images(raw_comments, max_images=6)
    linked_bvids = extract_linked_bvids(meta, raw_comments)

    # 3. 时间戳目录合并：官方章节 > 简介 > 置顶评论 > 前 10 条非置顶评论（>=2 条目录项），3 秒邻近去重
    official_chapters = _parse_official_chapters(view_points)
    outline_candidates: list[CleanedOutlineItem] = list(official_chapters)
    outline_candidates.extend(extract_timeline_outlines(meta.desc, source="desc"))
    if pinned_comment:
        outline_candidates.extend(
            extract_timeline_outlines(pinned_comment.content, source="pinned")
        )
    non_pinned_comments = [c for c in raw_comments if not c.pinned][:10]
    for comment in non_pinned_comments:
        comment_outlines = extract_timeline_outlines(comment.content, source="comment")
        if len(comment_outlines) >= 2:
            outline_candidates.extend(comment_outlines)

    timestamps_outline = merge_outline_items(outline_candidates, proximity_seconds=3.0)

    # 4. 字幕清洗合并、商单广告区间检测与有效语速/覆盖率统计
    subtitles, sponsor_ranges = clean_and_merge_subtitles(usable_subtitles)
    non_sponsor_subs = [p for p in subtitles if not p.is_sponsor]
    total_words = sum(len(p.text) for p in non_sponsor_subs)
    coverage = 0.0
    words_per_minute = 0.0
    if meta.duration > 0 and non_sponsor_subs:
        total_covered_sec = sum(
            max(0.0, p.end_seconds - p.start_seconds) for p in non_sponsor_subs
        )
        coverage = min(1.0, round(total_covered_sec / meta.duration, 2))
        if total_words > 0:
            words_per_minute = round(total_words / (meta.duration / 60.0), 1)

    # 5. 弹幕与 PBP 高能波峰挖掘与融合
    danmaku_peaks = analyze_danmaku_peaks(raw_danmaku, meta.duration)
    pbp_peaks = analyze_pbp_peaks(pbp_data, meta.duration)
    high_energy_points = merge_heat_peaks(danmaku_peaks, pbp_peaks, max_merged=8)

    # 6. 评论区文字轴 / 高信息原文挖掘（跳过置顶；非游戏视频启用严格门槛）
    entities = extract_entities(meta, raw_comments)
    axis_comments = mine_axis_comments(
        raw_comments,
        entities,
        skip_pinned=True,
        strict=(is_gameplay_hint is False),
    )

    return CleanedVideoBundle(
        meta=meta,
        clean_desc=clean_desc,
        timestamps_outline=timestamps_outline,
        subtitles=subtitles,
        pinned_comment=pinned_comment,
        curated_comments=curated_comments,
        high_energy_points=high_energy_points,
        subtitle_coverage_ratio=coverage,
        has_outline=len(timestamps_outline) >= 2,
        total_subtitle_words=total_words,
        subtitle_track=track,
        subtitle_trust=trust,
        axis_comments=axis_comments,
        gameplay=bool(is_gameplay_hint),
        official_chapters=official_chapters,
        pbp_peaks=pbp_peaks,
        comment_images=comment_images,
        sponsor_ranges=sponsor_ranges,
        linked_bvids=linked_bvids,
        words_per_minute=words_per_minute,
    )


__all__ = [
    "merge_outline_items",
    "run_ingest_pipeline",
]
