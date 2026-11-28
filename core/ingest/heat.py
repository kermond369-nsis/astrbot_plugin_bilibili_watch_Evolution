"""热度波峰分析引擎（弹幕密度 + B 站高能进度条 PBP 融合）。

纯函数、零网络/零外部 IO 依赖：
1. 过滤垃圾弹幕、无意义符号与单字符刷屏；
2. 自适应时间分桶识别弹幕爆发波峰并聚类核心情绪梗词（source="danmaku"）；
3. 解析 B 站原生高能进度条 PBP 曲线提取非相邻波峰（source="pbp"）；
4. 融合弹幕波峰与 PBP 波峰，邻近互证升级为 source="merged"，避免重复锚点。
"""

from __future__ import annotations

import collections
import math
import re
from dataclasses import replace
from typing import Sequence

from core.models import HighEnergyPoint, RawDanmakuItem

# 二次元/B 站常见高能情绪词表（用于提升关键词提取权重）
RESONANCE_KEYWORDS: set[str] = {
    "前方高能", "高能", "泪目", "草", "笑死", "大刀", "刀我", "猝不及防",
    "卧槽", "好帅", "燃起来了", "破防", "神作", "名场面", "封神", "声优不要钱",
    "心疼", "典", "绝了", "起飞", "要素过多", "梦开始的地方", "细节",
}

# 垃圾弹幕过滤正则（纯数字/符号/空白）
TRIVIAL_DANMAKU_RE = re.compile(r"^[\d\s\.\?\!\,\-\_\=\+\@\#\$\%\^\&\*\/\\~`]+$")


def filter_raw_danmaku(raw_danmaku: Sequence[RawDanmakuItem]) -> list[RawDanmakuItem]:
    """清洗单条弹幕：剔除无意义符号、单字符、负时间点与空内容。"""
    cleaned: list[RawDanmakuItem] = []
    for item in raw_danmaku:
        text = (item.text or "").strip()
        if len(text) < 2:
            continue
        if TRIVIAL_DANMAKU_RE.match(text):
            continue
        try:
            tp = float(item.time_point)
        except (TypeError, ValueError):
            continue
        if not math.isfinite(tp) or tp < 0.0:
            continue
        cleaned.append(RawDanmakuItem(time_point=round(tp, 2), text=text))
    return cleaned


def _extract_keywords_from_bin(
    items: Sequence[RawDanmakuItem],
    top_k: int = 4,
) -> list[str]:
    """从一个时间段的弹幕中聚类提取核心热词与情绪梗。"""
    freq: collections.Counter[str] = collections.Counter()

    for item in items:
        text = item.text
        matched_any = False
        for kw in RESONANCE_KEYWORDS:
            if kw in text:
                freq[kw] += 3
                matched_any = True

        if not matched_any and 2 <= len(text) <= 8:
            freq[text] += 1

    return [word for word, _ in freq.most_common(top_k)]


def analyze_danmaku_peaks(
    raw_danmaku: Sequence[RawDanmakuItem],
    duration: int,
    top_n: int = 6,
    min_bin_seconds: int = 10,
) -> list[HighEnergyPoint]:
    """分析弹幕密度并提取高能波峰点及其核心梗词（source="danmaku"）。"""
    valid_danmaku = filter_raw_danmaku(raw_danmaku)
    if not valid_danmaku or duration <= 0 or top_n <= 0:
        return []

    bin_size = max(min_bin_seconds, min(30, int(duration // 40) or 10))
    total_bins = int(math.ceil(duration / bin_size))

    bins: list[list[RawDanmakuItem]] = [[] for _ in range(total_bins)]
    for dm in valid_danmaku:
        idx = int(dm.time_point // bin_size)
        if 0 <= idx < total_bins:
            bins[idx].append(dm)

    counts = [len(b) for b in bins]
    if not counts or sum(counts) == 0:
        return []

    avg_count = sum(counts) / len(counts)
    ranked_indices = sorted(
        range(total_bins),
        key=lambda i: counts[i],
        reverse=True,
    )

    high_energy_points: list[HighEnergyPoint] = []
    selected_indices: set[int] = set()

    for idx in ranked_indices:
        if counts[idx] <= 1:
            break
        if any(abs(idx - chosen) <= 1 for chosen in selected_indices):
            continue

        selected_indices.add(idx)
        bin_items = bins[idx]
        intensity = round(counts[idx] / max(avg_count, 1.0), 2)
        center_time = round((idx * bin_size) + (bin_size / 2), 1)
        keywords = _extract_keywords_from_bin(bin_items)

        high_energy_points.append(
            HighEnergyPoint(
                time_point=min(center_time, float(duration)),
                intensity=intensity,
                top_keywords=keywords,
                source="danmaku",
            )
        )

        if len(high_energy_points) >= top_n:
            break

    high_energy_points.sort(key=lambda p: p.time_point)
    return high_energy_points


def analyze_pbp_peaks(
    pbp_data: dict | None,
    duration: int,
    top_n: int = 6,
) -> list[HighEnergyPoint]:
    """解析 B 站高能进度条（PBP）曲线，提取非相邻高能波峰点（source="pbp"）。"""
    if not isinstance(pbp_data, dict) or duration <= 0 or top_n <= 0:
        return []

    events = pbp_data.get("events")
    if not isinstance(events, dict):
        return []
    raw_values = events.get("default")
    if not isinstance(raw_values, list) or len(raw_values) < 2:
        return []

    values: list[float] = []
    for item in raw_values:
        try:
            fv = float(item)
            values.append(fv if math.isfinite(fv) and fv > 0.0 else 0.0)
        except (TypeError, ValueError):
            values.append(0.0)

    max_val = max(values, default=0.0)
    if max_val <= 0.0:
        return []

    avg_val = sum(values) / len(values)
    if max_val <= avg_val * 1.05:
        return []

    try:
        step_sec = float(pbp_data.get("step_sec") or 0.0)
    except (TypeError, ValueError):
        step_sec = 0.0
    if not math.isfinite(step_sec) or step_sec <= 0.0:
        step_sec = duration / len(values)

    n = len(values)
    min_gap_sec = min(12.0, max(step_sec * 2.0, duration * 0.04))
    min_sep_bins = max(2, int(round(min_gap_sec / max(step_sec, 1e-6))))
    if n <= top_n * 2:
        min_sep_bins = 2

    ranked_indices = sorted(range(n), key=lambda i: values[i], reverse=True)
    selected_indices: list[int] = []
    peaks: list[HighEnergyPoint] = []

    for idx in ranked_indices:
        val = values[idx]
        if val <= avg_val * 1.05:
            break
        if any(abs(idx - chosen) < min_sep_bins for chosen in selected_indices):
            continue

        selected_indices.append(idx)
        center_time = round(min(float(duration), idx * step_sec + step_sec / 2.0), 1)
        intensity = round(val / max(avg_val, 1e-6), 2)
        peaks.append(
            HighEnergyPoint(
                time_point=center_time,
                intensity=intensity,
                top_keywords=["高能进度条波峰"],
                source="pbp",
            )
        )
        if len(peaks) >= top_n:
            break

    peaks.sort(key=lambda p: p.time_point)
    return peaks


def merge_heat_peaks(
    danmaku_peaks: Sequence[HighEnergyPoint],
    pbp_peaks: Sequence[HighEnergyPoint],
    max_merged: int = 8,
    proximity_seconds: float = 12.0,
) -> list[HighEnergyPoint]:
    """融合弹幕波峰与 PBP 高能进度条波峰。

    - 单源存在时直接按热度截断至 `max_merged` 并按时间升序返回；
    - 双源并存时：与现有弹幕波峰距离 `< proximity_seconds` 的 PBP 波峰不新增重复点，
      而是将对应弹幕波峰升级为 `source="merged"`（取更高热度并保留弹幕热词）；
      其余独立 PBP 波峰按热度降序补足至 `max_merged`。
    """
    if max_merged <= 0:
        return []

    if not danmaku_peaks and not pbp_peaks:
        return []

    if not danmaku_peaks:
        picked = sorted(pbp_peaks, key=lambda p: p.intensity, reverse=True)[:max_merged]
        return sorted(
            (replace(p, top_keywords=list(p.top_keywords)) for p in picked),
            key=lambda p: p.time_point,
        )

    base = sorted(danmaku_peaks, key=lambda p: p.intensity, reverse=True)[:max_merged]
    merged: list[HighEnergyPoint] = [
        replace(p, top_keywords=list(p.top_keywords)) for p in base
    ]

    if not pbp_peaks:
        merged.sort(key=lambda p: p.time_point)
        return merged

    for peak in sorted(pbp_peaks, key=lambda p: p.intensity, reverse=True):
        nearest_idx: int | None = None
        nearest_dist = float("inf")
        for idx, existing in enumerate(merged):
            dist = abs(peak.time_point - existing.time_point)
            if dist < proximity_seconds and dist < nearest_dist:
                nearest_dist = dist
                nearest_idx = idx

        if nearest_idx is not None:
            existing = merged[nearest_idx]
            keywords = list(existing.top_keywords) or list(peak.top_keywords)
            merged[nearest_idx] = replace(
                existing,
                intensity=round(max(existing.intensity, peak.intensity), 2),
                top_keywords=keywords,
                source="merged",
            )
            continue

        if len(merged) < max_merged:
            merged.append(replace(peak, top_keywords=list(peak.top_keywords)))

    merged.sort(key=lambda p: p.time_point)
    return merged


__all__ = [
    "RESONANCE_KEYWORDS",
    "TRIVIAL_DANMAKU_RE",
    "filter_raw_danmaku",
    "analyze_danmaku_peaks",
    "analyze_pbp_peaks",
    "merge_heat_peaks",
]
