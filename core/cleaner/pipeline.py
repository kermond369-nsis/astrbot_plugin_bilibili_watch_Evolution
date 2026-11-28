"""清洗流水线编排器（Cleaning Pipeline Orchestrator）。

汇聚文本、弹幕、评论各个清洗器，将粗糙原始数据提纯为 CleanedVideoBundle，
并额外产出「证据可信度」与「评论区高信息原文」两份分析侧材料。
"""

from __future__ import annotations

from typing import Sequence

from core.cleaner.danmaku_cleaner import analyze_danmaku_peaks, analyze_pbp_peaks
from core.cleaner.text_cleaner import (
    clean_and_merge_subtitles,
    clean_comments,
    clean_description,
    extract_timeline_outlines,
)
from core.models import (
    CleanedOutlineItem,
    CleanedVideoBundle,
    RawComment,
    RawDanmakuItem,
    RawSubtitleItem,
    RawVideoMeta,
    SubtitleTrack,
)
from core.perception.evidence import (
    assess_subtitle_trust,
    extract_entities,
    is_gameplay,
    mine_axis_comments,
)


def _parse_official_chapters(
    view_points: Sequence[dict] | None,
) -> list[CleanedOutlineItem]:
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
        if sec < 0 or sec in seen:
            continue
        seen.add(sec)
        chapters.append(CleanedOutlineItem(seconds=sec, title=title))
    chapters.sort(key=lambda item: item.seconds)
    return chapters


def run_clean_pipeline(
    meta: RawVideoMeta,
    raw_subtitles: Sequence[RawSubtitleItem],
    raw_comments: Sequence[RawComment],
    raw_danmaku: Sequence[RawDanmakuItem],
    subtitle_track: SubtitleTrack | None = None,
    gameplay_mode: str = "auto",
    view_points: Sequence[dict] | None = None,
    pbp_data: dict | None = None,
    extra_text: str = "",
) -> CleanedVideoBundle:
    # 0. 字幕来源与可信度（错配的 AI 字幕不能进入事实材料）
    track = subtitle_track
    if track is None and raw_subtitles:
        track = SubtitleTrack(items=list(raw_subtitles), source="official")
    trust = assess_subtitle_trust(track, meta, raw_comments)
    usable_subtitles = list(raw_subtitles) if trust.usable else []

    # 1. 简介清洗
    clean_desc = clean_description(meta.desc)

    # 2. 评论清洗（提纯置顶与高赞精选）
    pinned_comment, curated_comments = clean_comments(raw_comments, max_count=12)

    # 3. 时间戳目录：B 站官方章节 > 简介 > 置顶评论 > 前 10 条非置顶评论（野生目录君）
    official_chapters = _parse_official_chapters(view_points)
    outline_candidates: list[CleanedOutlineItem] = list(official_chapters)
    outline_candidates.extend(extract_timeline_outlines(meta.desc))
    if pinned_comment:
        outline_candidates.extend(extract_timeline_outlines(pinned_comment.content))
    non_pinned_comments = [c for c in raw_comments if not c.pinned][:10]
    for comment in non_pinned_comments:
        comment_outlines = extract_timeline_outlines(comment.content)
        if len(comment_outlines) >= 2:
            outline_candidates.extend(comment_outlines)

    # 去重并排序（先出现的优先级更高）
    seen_sec: set[float] = set()
    timestamps_outline: list[CleanedOutlineItem] = []
    for item in outline_candidates:
        if item.seconds not in seen_sec:
            seen_sec.add(item.seconds)
            timestamps_outline.append(item)
    timestamps_outline.sort(key=lambda x: x.seconds)

    # 4. 字幕重组与清洗
    subtitles = clean_and_merge_subtitles(usable_subtitles)
    total_words = sum(len(p.text) for p in subtitles)
    coverage = 0.0
    if meta.duration > 0 and subtitles:
        total_covered_sec = sum(p.end_seconds - p.start_seconds for p in subtitles)
        coverage = min(1.0, round(total_covered_sec / meta.duration, 2))

    # 5. 弹幕高能波峰与 PBP 高能进度条波峰挖掘
    danmaku_peaks = analyze_danmaku_peaks(raw_danmaku, meta.duration)
    pbp_peaks = analyze_pbp_peaks(pbp_data, meta.duration)
    high_energy_points = list(danmaku_peaks)
    if pbp_peaks:
        if not high_energy_points:
            high_energy_points = list(pbp_peaks)
        else:
            max_merged = max(6, len(high_energy_points) + 2)
            for peak in sorted(pbp_peaks, key=lambda p: p.intensity, reverse=True):
                if len(high_energy_points) >= max_merged:
                    break
                if all(
                    abs(peak.time_point - existing.time_point) >= 12.0
                    for existing in high_energy_points
                ):
                    high_energy_points.append(peak)
            high_energy_points.sort(key=lambda p: p.time_point)

    # 6. 评论区文字轴 / 高信息原文
    entities = extract_entities(meta, raw_comments)
    axis_comments = mine_axis_comments(raw_comments, entities)

    # 7. 游戏实况判定（默认补充前 10 条评论内容，与早期预检逻辑保持一致）
    gameplay_extra = (
        extra_text
        if extra_text
        else " ".join(c.content for c in raw_comments[:10])[:800]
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
        gameplay=is_gameplay(meta, extra_text=gameplay_extra, mode=gameplay_mode),
        official_chapters=official_chapters,
        pbp_peaks=pbp_peaks,
    )
