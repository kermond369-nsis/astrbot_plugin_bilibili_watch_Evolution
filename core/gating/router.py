"""门控路由引擎（Gating & Routing System）。

根据清洗提纯后的 CleanedVideoBundle 特征（字幕覆盖率、时间戳目录、弹幕高能点、时长、是否游戏实况、视觉线索），
做出自适应执行规划（GatingPlan）：
1. 游戏实况分支：最高优先级，在视觉模式基础上额外生成底栏 HUD 时间带，供模型读费用/技能卡/血量变化；
2. 模式 C (HYBRID)：文本丰富但存在明显视觉线索（代码/PPT/评测/对比/图表/外观或提问带时间点）-> 图文混合轻量看图（优先 videoshot）；
3. 模式 A (TEXT_OUTLINE): 纯口播教程/讲解/访谈 -> 纯文本总结，跳过截帧，秒级响应，零视觉 Token 消耗；
4. 模式 B (VISUAL_MEME): 二次元切片/手书/MMD/无字幕梗 -> 弹幕热点+视觉关键帧，子代理多模态观察。
"""

from __future__ import annotations

import re

from core.media.frame_plan import plan_frame_count
from core.models import CleanedVideoBundle, GatingPlan, ProcessingMode

# 触发图文混合（HYBRID）轻量看图的视觉线索关键词
VISUAL_CUE_KEYWORDS = (
    "代码", "编程", "ppt", "演示", "评测", "测评", "对比", "跑分",
    "开箱", "图表", "数据", "榜单", "配装", "面板", "绘画", "剪辑",
    "摄影", "穿搭", "美食", "装修", "外观", "画面", "截图", "长啥样",
    "几分几秒",
)

# 从用户提问中提取时间点（支持 hh:mm:ss、mm:ss、X分Y秒、X分半、第X分钟、N秒 / Ns）
_QUESTION_TS_RE = re.compile(
    r"(?:(?<!\d:)(\d{1,2}):(\d{1,2}):(\d{2})(?!:\d))"
    r"|(?:(?<!\d:)(\d{1,2}):(\d{2})(?!:\d))"
    r"|(?:(\d{1,3})\s*分\s*(\d{1,2})\s*秒)"
    r"|(?:(\d{1,3})\s*分半)"
    r"|(?:第\s*(\d{1,3})\s*分钟?)"
    r"|(?:(?<!\d)(\d+(?:\.\d+)?)\s*(?:秒钟?|s\b))",
    re.IGNORECASE,
)


def extract_question_timestamps(question: str, duration: float = 0.0) -> list[float]:
    """从用户提问文本中提取提及的时间点（秒），按出现顺序去重。"""
    if not question:
        return []
    found: list[float] = []
    for match in _QUESTION_TS_RE.finditer(question):
        ts: float | None = None
        if match.group(1) is not None:
            h, m, s = int(match.group(1)), int(match.group(2)), int(match.group(3))
            if m < 60 and s < 60:
                ts = float(h * 3600 + m * 60 + s)
        elif match.group(4) is not None:
            m, s = int(match.group(4)), int(match.group(5))
            if s < 60:
                ts = float(m * 60 + s)
        elif match.group(6) is not None:
            m, s = int(match.group(6)), int(match.group(7))
            if s < 60:
                ts = float(m * 60 + s)
        elif match.group(8) is not None:
            ts = float(int(match.group(8)) * 60 + 30)
        elif match.group(9) is not None:
            ts = float(int(match.group(9)) * 60)
        elif match.group(10) is not None:
            ts = float(match.group(10))

        if ts is None or ts < 0.0:
            continue
        if duration > 0 and ts > duration:
            continue
        val = round(ts, 1)
        if val not in found:
            found.append(val)
    return found


class GatingRouter:
    def __init__(
        self,
        min_words_per_minute_for_text: int = 90,
        meme_danmaku_peaks_threshold: int = 2,
        default_meme_frame_count: int = 8,
    ):
        self.min_wpm_text = min_words_per_minute_for_text
        self.meme_dm_threshold = meme_danmaku_peaks_threshold
        self.default_meme_frame_count = default_meme_frame_count

    def decide(
        self,
        bundle: CleanedVideoBundle,
        hud_max_sheets: int = 6,
        *,
        question: str = "",
        hybrid_enabled: bool = True,
    ) -> GatingPlan:
        duration = max(1, bundle.meta.duration)
        duration_minutes = duration / 60.0
        words_per_minute = bundle.total_subtitle_words / max(0.5, duration_minutes)

        question_ts = extract_question_timestamps(question, float(duration))
        anchors = self._collect_anchors(bundle, question_ts)

        # 1. 最高优先级：游戏实况/攻略必须看画面（含 HUD），即使存在时间戳目录也不走纯文本
        if getattr(bundle, "gameplay", False):
            count = plan_frame_count(
                duration,
                bundle.total_subtitle_words,
                bundle.has_outline,
                gameplay=True,
            )
            frame_timestamps = self._plan_frame_timestamps(bundle, count, anchors, question_ts)
            sheets = max(1, min(12, int(hud_max_sheets or 6)))
            return GatingPlan(
                mode=ProcessingMode.VISUAL_MEME,
                reason=(
                    f"识别为游戏实况/攻略（{duration}s，字幕 {bundle.total_subtitle_words} 字），"
                    f"启用 {count} 帧场景证据+底栏 HUD 时间带（{sheets} 张上限）"
                ),
                need_frames=True,
                target_frame_count=count,
                target_frame_timestamps=frame_timestamps,
                system_prompt_type="gameplay",
                gameplay=True,
                need_hud=True,
                hud_max_sheets=sheets,
                anchor_timestamps=anchors,
            )

        # 2. 有时间戳目录 + 充足字幕 -> 视觉线索命中走 HYBRID，否则纯文本 TEXT_OUTLINE
        if bundle.has_outline and bundle.total_subtitle_words > 150:
            if hybrid_enabled and self._has_visual_cue(bundle, question, question_ts):
                frame_timestamps = self._plan_frame_timestamps(bundle, 6, anchors, question_ts)
                return GatingPlan(
                    mode=ProcessingMode.HYBRID,
                    reason=(
                        f"检测到完整时间戳目录（{len(bundle.timestamps_outline)}项）与充足字幕，"
                        "且命中视觉线索，走图文混合轻量看图模式"
                    ),
                    need_frames=True,
                    target_frame_count=6,
                    target_frame_timestamps=frame_timestamps,
                    system_prompt_type="hybrid_outline",
                    prefer_videoshot=True,
                    anchor_timestamps=anchors,
                )
            return GatingPlan(
                mode=ProcessingMode.TEXT_OUTLINE,
                reason=f"检测到完整时间戳目录（{len(bundle.timestamps_outline)}项）且字幕丰富，走纯文本极速纲要总结",
                need_frames=False,
                target_frame_count=0,
                system_prompt_type="tutorial_outline",
            )

        # 3. 字幕密度足够高（且时长在合理区间）-> 视觉线索命中走 HYBRID，否则纯文本口播
        if words_per_minute >= self.min_wpm_text and duration > 60:
            if hybrid_enabled and self._has_visual_cue(bundle, question, question_ts):
                frame_timestamps = self._plan_frame_timestamps(bundle, 6, anchors, question_ts)
                return GatingPlan(
                    mode=ProcessingMode.HYBRID,
                    reason=(
                        f"字幕字速高（{words_per_minute:.1f}字/分）且命中视觉线索，"
                        "启用图文混合轻量看图模式"
                    ),
                    need_frames=True,
                    target_frame_count=6,
                    target_frame_timestamps=frame_timestamps,
                    system_prompt_type="hybrid_outline",
                    prefer_videoshot=True,
                    anchor_timestamps=anchors,
                )
            return GatingPlan(
                mode=ProcessingMode.TEXT_OUTLINE,
                reason=f"字幕字速高（{words_per_minute:.1f}字/分），口播信息量充足，无需画面即可完整理解",
                need_frames=False,
                target_frame_count=0,
                system_prompt_type="speech_knowledge",
            )

        # 4. 画面与弹幕主导：二次元切片/手书/无字幕/台词碎
        count = max(
            self.default_meme_frame_count,
            plan_frame_count(duration, bundle.total_subtitle_words, bundle.has_outline),
        )
        frame_timestamps = self._plan_frame_timestamps(bundle, count, anchors, question_ts)

        return GatingPlan(
            mode=ProcessingMode.VISUAL_MEME,
            reason=f"字幕稀疏（{words_per_minute:.1f}字/分）或二次元高能视频，启用弹幕波峰({len(bundle.high_energy_points)}处)+关键帧视觉感知",
            need_frames=True,
            target_frame_count=len(frame_timestamps),
            target_frame_timestamps=frame_timestamps,
            system_prompt_type="visual_meme",
            anchor_timestamps=anchors,
        )

    @staticmethod
    def _has_visual_cue(
        bundle: CleanedVideoBundle,
        question: str,
        question_timestamps: list[float],
    ) -> bool:
        if question_timestamps:
            return True
        meta = bundle.meta
        haystack = " ".join(
            [
                meta.title or "",
                meta.tname or "",
                " ".join(meta.tags or []),
                bundle.clean_desc or meta.desc or "",
                question or "",
            ]
        ).lower()
        return any(kw in haystack for kw in VISUAL_CUE_KEYWORDS)

    @staticmethod
    def _collect_anchors(
        bundle: CleanedVideoBundle,
        question_timestamps: list[float],
    ) -> list[float]:
        """汇总优先锚点时间：提问时间点 > 弹幕波峰 > PBP 波峰 > 官方章节 > 野生目录。"""
        duration = float(max(1, bundle.meta.duration))
        ordered: list[float] = []

        def _add(ts: float, allow_edge: bool = False) -> None:
            val = round(float(ts), 1)
            if val < 0.0 or val > duration:
                return
            if not allow_edge and duration > 10 and (val <= 0.0 or val >= duration):
                return
            if all(abs(val - existing) >= 2.0 for existing in ordered):
                ordered.append(val)

        for ts in question_timestamps:
            _add(ts, allow_edge=True)

        for peak in sorted(
            bundle.high_energy_points or [],
            key=lambda p: (-p.intensity, p.time_point),
        ):
            _add(peak.time_point)

        for peak in sorted(
            getattr(bundle, "pbp_peaks", None) or [],
            key=lambda p: (-p.intensity, p.time_point),
        ):
            _add(peak.time_point)

        for chapter in getattr(bundle, "official_chapters", None) or []:
            _add(chapter.seconds)

        for outline in bundle.timestamps_outline or []:
            _add(outline.seconds)

        return ordered

    def _plan_frame_timestamps(
        self,
        bundle: CleanedVideoBundle,
        count: int,
        anchor_timestamps: list[float] | None = None,
        question_timestamps: list[float] | None = None,
    ) -> list[float]:
        """规划截帧时间戳（采样器不可用时的保底方案）：

        1. 优先采用提问时间点与高能/章节锚点；
        2. 均匀分布保底；
        3. 非提问锚点规避片头片尾 5%（黑屏与片头尾 Logo）。
        """
        duration = bundle.meta.duration
        if duration <= 5:
            return [1.0]

        start_safe = max(2.0, duration * 0.05)
        end_safe = min(duration - 2.0, duration * 0.95)
        q_set = set(question_timestamps or [])

        prioritized: list[float] = []
        if anchor_timestamps:
            for ts in anchor_timestamps:
                if ts in q_set or start_safe <= ts <= end_safe:
                    prioritized.append(ts)
        else:
            for peak in bundle.high_energy_points:
                if start_safe <= peak.time_point <= end_safe:
                    prioritized.append(peak.time_point)
            for outline in bundle.timestamps_outline:
                if start_safe <= outline.seconds <= end_safe:
                    prioritized.append(outline.seconds)

        # 均匀保底时间点
        step = (end_safe - start_safe) / max(1, count)
        uniform = [start_safe + step * (i + 0.5) for i in range(count)]

        selected: list[float] = []
        for ts in prioritized + uniform:
            if all(abs(ts - existing) >= 4.0 for existing in selected):
                selected.append(round(ts, 1))
            if len(selected) >= count:
                break

        return sorted(selected)
