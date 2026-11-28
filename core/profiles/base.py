"""v2.0 内容分析档案抽象基类与帧预算纯数学规划（零跨包依赖）。"""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Sequence

from core.models import CleanedVideoBundle, ContentCategory, GatingPlan

# 时长（秒）-> 基础帧数（无文本、普通运动），与历史 frame_plan 曲线严格一致
BASE_CURVE: tuple[tuple[float, int], ...] = (
    (15, 6),
    (30, 8),
    (60, 12),
    (120, 16),
    (300, 20),
    (600, 24),
    (900, 28),
    (1800, 36),
    (3600, 44),
)

# 游戏实况需要更密的画面证据，避免整段战斗只抽到几帧
GAMEPLAY_FLOOR = 18


def _interp(points: Sequence[tuple[float, float]], value: float) -> float:
    value = max(0.0, float(value or 0.0))
    if value <= points[0][0]:
        return float(points[0][1])
    for (left_x, left_y), (right_x, right_y) in zip(points, points[1:]):
        if value <= right_x:
            ratio = (value - left_x) / max(1e-9, right_x - left_x)
            return left_y + (right_y - left_y) * ratio
    return float(points[-1][1])


def plan_frame_count(
    duration: float,
    text_chars: int = 0,
    has_outline: bool = False,
    gameplay: bool = False,
) -> int:
    """返回建议截帧数（6~48），纯计算无 IO 与跨包依赖。

    - 文本越少，画面越重要，帧数上调；
    - 有结构化时间戳目录时，目录提供叙事骨架，帧数适度下调；
    - 游戏实况设下限，保证操作栏与阶段变化至少被覆盖到。
    """
    base = _interp(BASE_CURVE, duration)
    if text_chars >= 1200:
        base *= 0.72
    elif text_chars >= 400:
        base *= 0.86
    elif text_chars > 0:
        base *= 0.95
    else:
        base *= 1.15
    if has_outline:
        base *= 0.85
    if gameplay:
        base = max(base, GAMEPLAY_FLOOR)
    return int(max(6, min(48, round(base))))


def plan_frame_timestamps(
    duration: float,
    count: int,
    anchor_timestamps: Sequence[float] = (),
    question_timestamps: Sequence[float] = (),
) -> list[float]:
    """规划保底截帧时间戳（秒，升序）。

    1. 优先采用提问时间点与高能/章节锚点；
    2. 均匀分布补足剩余帧预算；
    3. 非提问锚点规避片头片尾 5%（黑屏与片头尾 Logo）。
    """
    target = int(count or 0)
    if target <= 0:
        return []
    dur = float(duration or 0.0)
    if dur <= 5.0:
        return [round(max(0.5, min(1.0, dur * 0.5)), 1)] if dur > 0 else [1.0]

    start_safe = max(2.0, dur * 0.05)
    end_safe = min(dur - 2.0, dur * 0.95)
    if end_safe <= start_safe:
        start_safe = 0.0
        end_safe = dur

    q_set = {round(float(ts), 1) for ts in question_timestamps}
    prioritized: list[float] = []
    for raw_ts in anchor_timestamps:
        ts = round(float(raw_ts), 1)
        if ts < 0.0 or ts > dur:
            continue
        if ts in q_set or start_safe <= ts <= end_safe:
            prioritized.append(ts)

    step = (end_safe - start_safe) / max(1, target)
    uniform = [start_safe + step * (i + 0.5) for i in range(target)]
    min_gap = min(4.0, max(1.0, step * 0.75))

    selected: list[float] = []
    for ts in prioritized + uniform:
        val = round(float(ts), 1)
        gap = 1.5 if val in q_set else min_gap
        if all(abs(val - existing) >= gap for existing in selected):
            selected.append(val)
        if len(selected) >= target:
            break

    return sorted(selected)


class AnalysisProfile(ABC):
    """内容分析档案基类：封装单类内容的执行计划与 System Prompt。"""

    category: ContentCategory
    system_prompt_type: str

    @abstractmethod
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
        """基于清洗结果生成统一的 GatingPlan 执行计划。"""

    @abstractmethod
    def system_prompt(self) -> str:
        """返回该内容大类专用的 System Prompt。"""


__all__ = [
    "BASE_CURVE",
    "GAMEPLAY_FLOOR",
    "plan_frame_count",
    "plan_frame_timestamps",
    "AnalysisProfile",
]
