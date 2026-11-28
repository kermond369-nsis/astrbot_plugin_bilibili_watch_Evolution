"""v2.0 内容分类器与门控计划生成（纯计算，零 IO）。

负责精准区分四大内容大类并输出统一 GatingPlan：
1. GAMEPLAY    ：实机对局/流程攻略/凹轴 -> 1080P30 + 上下双区 HUD + 评论配装图；
2. KNOWLEDGE   ：科技/科普/新闻/教程/评测/游戏杂谈（字幕丰富 + 视觉线索）-> 720P/videoshot + 字幕；
3. SPEECH      ：纯口播/播客/访谈（字幕丰富 + 无视觉线索）-> 纯文本 0 帧极速总结；
4. VISUAL_MEME ：番剧/手书/MAD/预告/无字幕或字幕被剥离 -> 720P 抽帧 + 弹幕/PBP 锚点。
"""

from __future__ import annotations

import re
from typing import Sequence

from core.models import (
    CleanedVideoBundle,
    ContentCategory,
    GatingPlan,
    ProcessingMode,
    RawVideoMeta,
    StreamPurpose,
)
from core.profiles.base import plan_frame_count, plan_frame_timestamps

# ---------------------------------------------------------------------
# 1. 提问时间点提取
# ---------------------------------------------------------------------

_QUESTION_TS_RE = re.compile(
    r"(?:(?<!\d[:：])(\d{1,2})[:：](\d{1,2})[:：](\d{2})(?![:：]\d))"
    r"|(?:(?<!\d[:：])(\d{1,2})[:：](\d{2})(?![:：]\d))"
    r"|(?:(?:第\s*)?(\d{1,3})\s*分\s*(\d{1,2})\s*秒)"
    r"|(?:(?:第\s*)?(\d{1,3})\s*分半)"
    r"|(?:第\s*(\d{1,3})\s*分钟?(?!\s*(?:半|\d{1,2}\s*秒)))"
    r"|(?:(?<![\da-zA-Z_])(\d+(?:\.\d+)?)\s*(?:秒钟?|s(?![a-zA-Z0-9_])))",
    re.IGNORECASE,
)


def extract_question_timestamps(question: str, duration: float = 0.0) -> list[float]:
    """从用户提问文本中提取提及的时间点（秒），按出现顺序去重。

    支持 hh:mm:ss、mm:ss（含全角冒号）、X分Y秒、X分半、第X分钟、N秒 / Ns。
    """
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


# ---------------------------------------------------------------------
# 2. 游戏实况识别与评分（修复杂谈/预告/配队码误判）
# ---------------------------------------------------------------------

# 剔除简介或置顶里的 base64 分享码，避免“配队码：H4sI...”误触发“配队”
_SHARE_CODE_RE = re.compile(
    r"(?:配队码|阵容码|卡组码|分享码)\s*[:：]\s*[A-Za-z0-9+/=_-]{12,}",
    re.IGNORECASE,
)

# 强负向非实机线索（杂谈、吐槽、预告、二创、资讯等）
NON_GAMEPLAY_CUES_ZH: tuple[str, ...] = (
    "杂谈", "吐槽", "盘点", "剧情", "科普", "资讯", "新闻", "评测", "测评",
    "排行", "讨论", "二创", "鬼畜", "整活", "聊一聊", "开箱", "发布会",
    "预告", "声优", "手书", "翻唱", "解析", "鉴赏", "日报", "观察",
)
NON_GAMEPLAY_CUES_ASCII: tuple[str, ...] = (
    "trailer", "pv", "mv", "mad", "amv", "mmd",
)
_NON_GAMEPLAY_ASCII_RES: tuple[tuple[str, re.Pattern[str]], ...] = tuple(
    (kw, re.compile(rf"(?<![a-z0-9]){re.escape(kw)}(?![a-z0-9])", re.IGNORECASE))
    for kw in NON_GAMEPLAY_CUES_ASCII
)

# 强正向实机/战斗/凹轴关键词（中文字面 + 边界匹配英文/编号）
POSITIVE_GAMEPLAY_ZH: tuple[str, ...] = (
    "一刀", "两刀", "总力战", "大决战", "制约解除", "深渊", "危机合约", "剿灭",
    "通关", "速通", "无伤", "竞速", "打法", "实况", "作业", "轴图", "文字轴",
    "技能循环", "配队", "练度", "攻略", "副本", "爬塔", "游戏录屏", "战术对抗",
    "选牌",
)
_POSITIVE_GAMEPLAY_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("实战", re.compile(r"实战(?:演示)?")),
    ("boss", re.compile(r"(?<![a-z])boss(?![a-z])", re.IGNORECASE)),
    ("tm", re.compile(r"(?<![a-z])tm(?:\d+|(?![a-z]))", re.IGNORECASE)),
    ("insane", re.compile(r"(?<![a-z])insane(?![a-z])", re.IGNORECASE)),
    ("torment", re.compile(r"(?<![a-z])torment(?![a-z])", re.IGNORECASE)),
    ("lunatic", re.compile(r"(?<![a-z])lunatic(?![a-z])", re.IGNORECASE)),
)

# 用于高密度口播惩罚豁免的「明确实战/凹轴词」
EXPLICIT_COMBAT_ZH: tuple[str, ...] = (
    "一刀", "两刀", "总力战", "大决战", "制约解除", "深渊", "危机合约",
    "速通", "无伤", "实况", "作业", "文字轴", "选牌",
)
_EXPLICIT_COMBAT_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(?<![a-z])tm(?:\d+|(?![a-z]))", re.IGNORECASE),
    re.compile(r"(?<![a-z])ins(?:ane)?(?![a-z])", re.IGNORECASE),
    re.compile(r"(?<![a-z])torment(?![a-z])", re.IGNORECASE),
    re.compile(r"(?<![a-z])lunatic(?![a-z])", re.IGNORECASE),
)

GAME_PARTITION_TIDS: frozenset[int] = frozenset({17, 65, 171, 172, 173, 2064, 2079})


def _strip_share_codes(text: str) -> str:
    if not text:
        return ""
    return _SHARE_CODE_RE.sub(" ", text)


def _has_explicit_combat_cue(text: str) -> bool:
    if not text:
        return False
    lowered = text.lower()
    if any(kw in lowered for kw in EXPLICIT_COMBAT_ZH):
        return True
    return any(pat.search(text) is not None for pat in _EXPLICIT_COMBAT_PATTERNS)


def score_gameplay(
    meta: RawVideoMeta,
    extra_text: str = "",
    pinned_text: str = "",
    wpm: float = 0.0,
    subtitle_cov: float = 0.0,
) -> tuple[int, list[str]]:
    """计算游戏实况/攻略得分及命中明细（>= 3 判定为实机攻略）。"""
    title_raw = _strip_share_codes(meta.title or "")
    desc_clean = _strip_share_codes(meta.desc or "")
    pinned_clean = _strip_share_codes(pinned_text or "")
    extra_clean = _strip_share_codes(extra_text or "")
    tags_list = [str(t or "") for t in (meta.tags or [])]
    tags_text = " ".join(tags_list)

    title_lower = title_raw.lower()
    tags_lower = tags_text.lower()
    rest_text = " ".join(part for part in (desc_clean, pinned_clean, extra_clean, tags_text) if part)
    rest_lower = rest_text.lower()

    score = 0
    reasons: list[str] = []
    has_negative_cue = False

    # 1. 负向非实机线索（杂谈/预告/评测/二创等）：标题 -4，标签 -2
    for cue in NON_GAMEPLAY_CUES_ZH:
        if cue in title_lower:
            score -= 4
            has_negative_cue = True
            reasons.append(f"标题非实机词:{cue}(-4)")
        elif cue in tags_lower:
            score -= 2
            has_negative_cue = True
            reasons.append(f"标签非实机词:{cue}(-2)")

    for cue, pat in _NON_GAMEPLAY_ASCII_RES:
        if pat.search(title_raw):
            score -= 4
            has_negative_cue = True
            reasons.append(f"标题非实机词:{cue}(-4)")
        elif pat.search(tags_text):
            score -= 2
            has_negative_cue = True
            reasons.append(f"标签非实机词:{cue}(-2)")

    # 2. 正向实机/凹轴关键词：标题 +2，简介/置顶/标签 +1
    for kw in POSITIVE_GAMEPLAY_ZH:
        if kw in title_lower:
            score += 2
            reasons.append(f"标题实机词:{kw}(+2)")
        elif kw in rest_lower:
            score += 1
            reasons.append(f"正文实机词:{kw}(+1)")

    for label, pat in _POSITIVE_GAMEPLAY_PATTERNS:
        if pat.search(title_raw):
            score += 2
            reasons.append(f"标题实机词:{label}(+2)")
        elif pat.search(rest_text):
            score += 1
            reasons.append(f"正文实机词:{label}(+1)")

    # 3. 游戏分区加分：仅在未命中非实机杂谈/预告词时才 +1
    is_game_partition = (
        int(meta.tid or 0) in GAME_PARTITION_TIDS
        or int(meta.tid_v2 or 0) in GAME_PARTITION_TIDS
        or "游戏" in (meta.tname or "")
    )
    if is_game_partition and not has_negative_cue:
        score += 1
        reasons.append(f"游戏分区:{meta.tname or meta.tid or meta.tid_v2}(+1)")

    # 4. 高密度口播惩罚：语速高且覆盖率高，标题/置顶又无明确战斗/凹轴词 -> -2
    if float(wpm or 0.0) >= 220.0 and float(subtitle_cov or 0.0) >= 0.7:
        if not _has_explicit_combat_cue(f"{title_raw} {pinned_clean}"):
            score -= 2
            reasons.append(f"高密度口播无实机轴词(wpm={wpm:.0f},cov={subtitle_cov:.2f})(-2)")

    return score, reasons


def is_gameplay(
    meta: RawVideoMeta,
    extra_text: str = "",
    mode: str = "auto",
    *,
    pinned_text: str = "",
    wpm: float = 0.0,
    subtitle_cov: float = 0.0,
) -> bool:
    """判定是否为游戏实况/流程攻略（mode: auto | on | off）。"""
    normalized = (mode or "auto").strip().lower()
    if normalized == "on":
        return True
    if normalized == "off":
        return False
    score, _ = score_gameplay(
        meta,
        extra_text=extra_text,
        pinned_text=pinned_text,
        wpm=wpm,
        subtitle_cov=subtitle_cov,
    )
    return score >= 3


# ---------------------------------------------------------------------
# 3. 知识图文线索与锚点聚合
# ---------------------------------------------------------------------

KNOWLEDGE_VISUAL_CUES_ZH: tuple[str, ...] = (
    "代码", "编程", "演示", "评测", "测评", "对比", "跑分", "开箱", "图表",
    "数据", "榜单", "配装", "面板", "绘画", "剪辑", "摄影", "穿搭", "美食",
    "装修", "外观", "画面", "截图", "长啥样", "几分几秒", "科普", "解读",
    "规范", "协议", "标准", "参数", "架构", "硬件", "数码", "科技", "资讯",
    "新闻", "芯片", "充电", "显卡", "原理", "杂谈", "系统", "机制", "日报",
    "观察", "软件", "教程",
)
_KNOWLEDGE_VISUAL_ASCII_RES: tuple[re.Pattern[str], ...] = (
    re.compile(r"(?<![a-z0-9])ppt(?![a-z0-9])", re.IGNORECASE),
    re.compile(r"(?<![a-z0-9])cpu(?![a-z0-9])", re.IGNORECASE),
    re.compile(r"(?<![a-z0-9])gpu(?![a-z0-9])", re.IGNORECASE),
    # 独立 AI 词（支持中文紧邻如“AI日报”）或驼峰后缀（如 OpenAI / GenAI），避免误命中 gmail/daily/main
    re.compile(r"(?:(?<![a-z0-9])ai(?![a-z0-9]))", re.IGNORECASE),
    re.compile(r"(?<=[a-z])AI(?![a-z0-9])"),
)

KNOWLEDGE_TNAMES: frozenset[str] = frozenset({
    "数码", "软件应用", "计算机技术", "极客diy", "科学科普",
    "科技资讯", "数码科技", "财经商业", "科工机械",
})
KNOWLEDGE_TIDS: frozenset[int] = frozenset({
    95, 201, 207, 230, 231, 232, 233, 2098, 2103,
})


def has_knowledge_visual_cue(
    bundle: CleanedVideoBundle,
    question: str = "",
    question_ts: Sequence[float] = (),
) -> bool:
    """判断字幕丰富的视频是否需要走 KNOWLEDGE（图文混合轻量看图）。"""
    if question_ts:
        return True
    if bundle.comment_images:
        return True

    meta = bundle.meta
    tname_norm = (meta.tname or "").strip().lower()
    if tname_norm in KNOWLEDGE_TNAMES:
        return True
    if int(meta.tid or 0) in KNOWLEDGE_TIDS or int(meta.tid_v2 or 0) in KNOWLEDGE_TIDS:
        return True

    raw_haystack = " ".join(
        [
            meta.title or "",
            meta.tname or "",
            " ".join(meta.tags or []),
            bundle.clean_desc or meta.desc or "",
            question or "",
        ]
    )
    lowered = raw_haystack.lower()
    if any(kw in lowered for kw in KNOWLEDGE_VISUAL_CUES_ZH):
        return True
    return any(pat.search(raw_haystack) is not None for pat in _KNOWLEDGE_VISUAL_ASCII_RES)


def collect_anchor_timestamps(
    bundle: CleanedVideoBundle,
    question_ts: Sequence[float] = (),
) -> list[float]:
    """按优先级聚合锚点时间：提问时间点 > 弹幕高能 > PBP 波峰 > 官方章节 > 野生目录。"""
    duration = float(max(1, bundle.meta.duration or 0))
    ordered: list[float] = []

    def _add(ts: float, allow_edge: bool = False) -> None:
        val = round(float(ts), 1)
        if val < 0.0 or val > duration:
            return
        if not allow_edge and duration > 10.0 and (val <= 0.0 or val >= duration):
            return
        if all(abs(val - existing) >= 2.0 for existing in ordered):
            ordered.append(val)

    for ts in question_ts:
        _add(ts, allow_edge=True)

    for peak in sorted(
        bundle.high_energy_points or [],
        key=lambda p: (-p.intensity, p.time_point),
    ):
        _add(peak.time_point)

    for peak in sorted(
        bundle.pbp_peaks or [],
        key=lambda p: (-p.intensity, p.time_point),
    ):
        _add(peak.time_point)

    for chapter in bundle.official_chapters or []:
        _add(chapter.seconds)

    for outline in bundle.timestamps_outline or []:
        _add(outline.seconds)

    return ordered


# ---------------------------------------------------------------------
# 4. 统一分类与 GatingPlan 构建
# ---------------------------------------------------------------------


def _effective_wpm(bundle: CleanedVideoBundle, duration: int) -> float:
    if bundle.total_subtitle_words <= 0:
        return 0.0
    if bundle.words_per_minute and bundle.words_per_minute > 0:
        return float(bundle.words_per_minute)
    return float(bundle.total_subtitle_words) / max(0.5, duration / 60.0)


def classify_and_plan(
    bundle: CleanedVideoBundle,
    hud_max_sheets: int = 6,
    *,
    question: str = "",
    hybrid_enabled: bool = True,
    gameplay_mode: str = "auto",
    min_wpm_text: float = 90.0,
    default_meme_frame_count: int = 8,
) -> GatingPlan:
    """将清洗后的视频数据路由到四大内容档案之一，生成统一 GatingPlan。"""
    duration = max(1, int(bundle.meta.duration or 0))
    wpm = _effective_wpm(bundle, duration)
    subtitle_cov = (
        float(bundle.subtitle_coverage_ratio or 0.0)
        if bundle.total_subtitle_words > 0
        else 0.0
    )
    pinned_text = bundle.pinned_comment.content if bundle.pinned_comment else ""

    question_ts = extract_question_timestamps(question, float(duration))
    anchors = collect_anchor_timestamps(bundle, question_ts)

    gp_mode = (gameplay_mode or "auto").strip().lower()
    gp_score, gp_reasons = score_gameplay(
        bundle.meta,
        pinned_text=pinned_text,
        wpm=wpm,
        subtitle_cov=subtitle_cov,
    )
    if gp_mode == "on":
        is_gp = True
    elif gp_mode == "off":
        is_gp = False
    else:
        # 尊重自动评分（>=3），若上游显式标 gameplay=True 且无负向否决分亦认可
        is_gp = gp_score >= 3 or (bool(bundle.gameplay) and gp_score >= 0)

    # 1. GAMEPLAY（最高优先级：实机对局/凹轴必须看 1080P30 + 双区 HUD + 评论配装图）
    if is_gp:
        count = plan_frame_count(
            duration,
            bundle.total_subtitle_words,
            bundle.has_outline,
            gameplay=True,
        )
        frame_timestamps = plan_frame_timestamps(duration, count, anchors, question_ts)
        sheets = max(1, min(12, int(hud_max_sheets or 6)))
        reason_detail = "、".join(gp_reasons[:4]) if gp_reasons else f"mode={gp_mode}"
        return GatingPlan(
            mode=ProcessingMode.VISUAL_MEME,
            reason=(
                f"识别为游戏实况/攻略（{duration}s，得分 {gp_score}：{reason_detail}），"
                f"启用 1080P30 {count} 帧场景 + 上下双区 HUD（上限 {sheets} 张）+ 评论附图"
            ),
            category=ContentCategory.GAMEPLAY,
            stream_purpose=StreamPurpose.SHARP_1080P30,
            need_frames=True,
            target_frame_count=count,
            target_frame_timestamps=frame_timestamps,
            system_prompt_type="gameplay",
            gameplay=True,
            need_hud=True,
            need_dual_hud=True,
            hud_max_sheets=sheets,
            include_comment_images=True,
            max_comment_images=6,
            prefer_videoshot=False,
            anchor_timestamps=anchors,
        )

    # 2. 字幕丰富：区分 KNOWLEDGE（图文混合）与 SPEECH（纯口播 0 帧）
    subtitle_rich = (
        (bundle.has_outline and bundle.total_subtitle_words > 150)
        or (wpm >= float(min_wpm_text) and duration > 60)
    )
    if subtitle_rich:
        if hybrid_enabled and has_knowledge_visual_cue(bundle, question, question_ts):
            knowledge_frames = 12 if duration > 600 else 6
            frame_timestamps = plan_frame_timestamps(
                duration, knowledge_frames, anchors, question_ts
            )
            has_img = bool(bundle.comment_images)
            return GatingPlan(
                mode=ProcessingMode.HYBRID,
                reason=(
                    f"字幕丰富（{bundle.total_subtitle_words} 字，{wpm:.1f} 字/分）"
                    f"且命中知识/视觉线索，启用 KNOWLEDGE 图文混合看图（{knowledge_frames} 帧，优先 videoshot"
                    + (" + 长片 720P 关键帧增强）" if knowledge_frames > 6 or question_ts else "）")
                ),
                category=ContentCategory.KNOWLEDGE,
                stream_purpose=StreamPurpose.FAST_720P,
                need_frames=True,
                target_frame_count=knowledge_frames,
                target_frame_timestamps=frame_timestamps,
                system_prompt_type="knowledge",
                gameplay=False,
                need_hud=False,
                need_dual_hud=False,
                hud_max_sheets=0,
                include_comment_images=has_img,
                max_comment_images=6,
                prefer_videoshot=True,
                anchor_timestamps=anchors,
            )

        return GatingPlan(
            mode=ProcessingMode.TEXT_OUTLINE,
            reason=(
                f"字幕丰富（{bundle.total_subtitle_words} 字，{wpm:.1f} 字/分）"
                "且无强视觉依赖，走 SPEECH 纯文本 0 帧极速总结"
            ),
            category=ContentCategory.SPEECH,
            stream_purpose=StreamPurpose.AUDIO_ONLY,
            need_frames=False,
            target_frame_count=0,
            target_frame_timestamps=[],
            system_prompt_type="speech",
            gameplay=False,
            need_hud=False,
            need_dual_hud=False,
            hud_max_sheets=0,
            include_comment_images=False,
            max_comment_images=0,
            prefer_videoshot=False,
            anchor_timestamps=anchors,
        )

    # 3. 低/无字幕（含 AI 字幕被剥离/错配拦截、预告片、手书、二次元梗）-> VISUAL_MEME
    count = max(
        int(default_meme_frame_count),
        plan_frame_count(duration, bundle.total_subtitle_words, bundle.has_outline),
    )
    frame_timestamps = plan_frame_timestamps(duration, count, anchors, question_ts)
    target_count = count if duration > 5 else max(1, len(frame_timestamps))
    return GatingPlan(
        mode=ProcessingMode.VISUAL_MEME,
        reason=(
            f"低/无字幕视频（{bundle.total_subtitle_words} 字，{wpm:.1f} 字/分），"
            f"启用 VISUAL_MEME 720P 抽帧（{target_count} 帧）+ 弹幕/PBP 锚点"
        ),
        category=ContentCategory.VISUAL_MEME,
        stream_purpose=StreamPurpose.FAST_720P,
        need_frames=True,
        target_frame_count=target_count,
        target_frame_timestamps=frame_timestamps,
        system_prompt_type="visual_meme",
        gameplay=False,
        need_hud=False,
        need_dual_hud=False,
        hud_max_sheets=0,
        include_comment_images=bool(bundle.comment_images),
        max_comment_images=6,
        prefer_videoshot=False,
        anchor_timestamps=anchors,
    )


__all__ = [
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
]
