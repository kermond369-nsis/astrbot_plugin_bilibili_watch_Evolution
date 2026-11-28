"""文本维度清洗与商单检测引擎（Ingest Text Cleaner）。

纯函数、零网络/零外部 IO 依赖，负责：
1. 视频简介去广告/引流/URL/纯标签堆砌并限长；
2. 时间戳目录（野生目录君）提取（修复 `【00:51】` 括号残留 bug）；
3. 口播商单/恰饭广告段落检测；
4. 字幕清洗、填充词过滤、智能段落合并与广告区间汇总。
"""

from __future__ import annotations

import re
from typing import Sequence

from core.models import (
    CleanedOutlineItem,
    CleanedSubtitleParagraph,
    RawSubtitleItem,
)

# 常见引流/广告特征词（用于简介与评论行过滤）
AD_KEYWORDS: tuple[str, ...] = (
    "微信", "公众号", "淘宝", "店铺", "商务合作", "邮箱", "企鹅群", "qq群",
    "交流群", "加群", "电报", "telegram", "赞助", "patreon", "爱发电",
    "b站群", "打赏", "代练", "接单", "壁纸在群", "免责声明", "侵权请联系",
    "关注我", "私信", "互关", "好物推荐", "返利", "优惠券", "链接放在",
    "螃蟹账号", "交易猫", "买家购买", "账号交易", "出号", "收号",
)

AD_LINE_PATTERN = re.compile(
    r"(?:v|vx|wx|qq|群号|合作|邮箱|淘宝|店铺|优惠券|进群|同款)[：:\s]*[a-zA-Z0-9_\-\.\@]{4,}",
    re.IGNORECASE,
)

URL_PATTERN = re.compile(r"https?://[^\s，。！？、）)】\]]+", re.IGNORECASE)

# 时间戳目录正则：支持 `01:23 标题`、`1:05:20 标题`、`【00:51】 2. 小克化身`、`00:00-01:20 开场`
OUTLINE_PATTERN = re.compile(
    r"(?:^|[^\d:])((?:(?:\d{1,2}:)?\d{1,2}:\d{2}))"
    r"(?:[ \t]*[-~～—–][ \t]*(?:\d{1,2}:)?\d{1,2}:\d{2})?"
    r"[ \t\]】）)」』>]*((?:(?!\d{1,2}:\d{2})[^\n\r,，。！？]){2,40})",
    re.MULTILINE,
)

# 目录标题前缀剥离字符（修复 `【00:51】 2. 小克化身` 残留 `】` 等括号/分隔符）
OUTLINE_TITLE_STRIP_LEFT = " \t-:：|丨】]）)」』>—–~"
OUTLINE_TITLE_STRIP_RIGHT = " \t-:：|丨—–~"
_BRACKET_PAIRS: tuple[tuple[str, str], ...] = (
    ("【", "】"),
    ("[", "]"),
    ("(", ")"),
    ("（", "）"),
    ("「", "」"),
    ("『", "』"),
    ("<", ">"),
)
_OPEN_BRACKETS = "".join(pair[0] for pair in _BRACKET_PAIRS)
_CLOSE_BRACKETS = "".join(pair[1] for pair in _BRACKET_PAIRS)

# 常见口语废话/填充词正则（字幕清洗）
FILLER_WORDS_PATTERN = re.compile(
    r"(?:就是说|然后呢?|那什么|那个那个|嗯嗯?|啊啊?|呃呃?|也就是说|其实呢?)",
    re.IGNORECASE,
)

# 口播商单/恰饭广告检测正则
SPONSOR_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"有请(?:我们的|今天的|本期的)?甲方"),
    re.compile(r"感谢.{0,20}赞助"),
    re.compile(r"(?:本期(?:视频|节目|内容)?|本视频)由.{0,20}(?:赞助|独家冠名|冠名|支持播出|提供支持)"),
    re.compile(r"恰(?:个|一波)?饭"),
    re.compile(r"自用的.{0,12}加速器"),
    re.compile(r"置顶链接.{0,15}(?:优惠|领券|下单|折扣|立减|福利)"),
    re.compile(r"评论区置顶.{0,15}(?:领券|优惠|下单|链接|福利|立减)"),
    re.compile(r"(?:置顶|简介|下方|评论区).{0,8}(?:链接|评论).{0,15}(?:优惠|领券|下单|购买|立减|折扣)"),
    re.compile(r"点击.{0,10}(?:小黄车|蓝链|下方链接|置顶链接|购物车)"),
    re.compile(r"专属(?:优惠码|折扣码|口令|福利|链接|兑换码)"),
    re.compile(r"(?:使用|输入|报)(?:我的|专属)?(?:口令|优惠码|兑换码|暗号)"),
    re.compile(r"(?:金主|甲方)爸爸"),
    re.compile(r"(?:进入|下面有请).{0,10}(?:恰饭|广告环节|赞助|甲方|金主)"),
    re.compile(r"满\d+减\d+.{0,15}(?:券|优惠|下单|链接)"),
)

_ASCII_WORD_END_RE = re.compile(r"[A-Za-z0-9]$")
_ASCII_WORD_START_RE = re.compile(r"^[A-Za-z0-9]")


def parse_timestamp_to_seconds(ts_str: str) -> float | None:
    """将 mm:ss 或 hh:mm:ss 转换为秒数。"""
    normalized = (ts_str or "").strip().replace("：", ":")
    parts = normalized.split(":")
    try:
        if len(parts) == 2:
            minutes = int(parts[0])
            seconds = float(parts[1])
            if minutes < 0 or seconds < 0 or seconds >= 60:
                return None
            return minutes * 60 + seconds
        if len(parts) == 3:
            hours = int(parts[0])
            minutes = int(parts[1])
            seconds = float(parts[2])
            if hours < 0 or minutes < 0 or minutes >= 60 or seconds < 0 or seconds >= 60:
                return None
            return hours * 3600 + minutes * 60 + seconds
    except (TypeError, ValueError):
        return None
    return None


def _clean_outline_title(raw_title: str) -> str:
    """清理章节标题前后的括号残留与分隔符，同时保留标题内成对括号（如 `（低配）`）。"""
    title = raw_title.lstrip(OUTLINE_TITLE_STRIP_LEFT).rstrip(OUTLINE_TITLE_STRIP_RIGHT)
    changed = True
    while changed and title:
        changed = False
        # 剥离尾部不成对的右括号（如 `【00:51 2. 小克化身】` -> `2. 小克化身`）
        for opener, closer in _BRACKET_PAIRS:
            if title.endswith(closer) and title.count(closer) > title.count(opener):
                title = title[:-1].rstrip(OUTLINE_TITLE_STRIP_RIGHT)
                changed = True
                break
        if changed:
            continue
        # 剥离尾部不成对的左括号（同行连续时间戳如 `【00:00】 开场 【01:25】` 留下的 `【`）
        for opener, closer in _BRACKET_PAIRS:
            if title.endswith(opener) and title.count(opener) > title.count(closer):
                title = title[:-1].rstrip(OUTLINE_TITLE_STRIP_RIGHT)
                changed = True
                break
        if changed:
            continue
        # 再做一次前缀清理（防嵌套符号）
        trimmed = title.lstrip(OUTLINE_TITLE_STRIP_LEFT)
        if trimmed != title:
            title = trimmed
            changed = True
    return title.strip()


def clean_description(desc: str, max_lines: int = 16, max_chars: int = 1200) -> str:
    """清洗视频简介：

    1. 剥离网址、群号、商务合作、免责声明等推广垃圾；
    2. 过滤纯话题 Tag 堆砌；
    3. 截取前排真正说明视频内容的有效文本（最多 max_lines 行且不超过 max_chars 字）。
    """
    if not desc:
        return ""

    lines = [line.strip() for line in desc.splitlines()]
    clean_lines: list[str] = []
    total_chars = 0

    for line in lines:
        if not line:
            continue

        line_lower = line.lower()
        if any(keyword in line_lower for keyword in AD_KEYWORDS):
            continue
        if AD_LINE_PATTERN.search(line):
            continue

        line_no_url = URL_PATTERN.sub("", line).strip()
        if not line_no_url:
            continue

        # 过滤全是 #话题 的堆砌行
        if line_no_url.startswith("#") and line_no_url.count("#") >= 3:
            continue

        sep = 1 if clean_lines else 0
        if max_chars > 0 and total_chars + sep + len(line_no_url) > max_chars:
            remaining = max_chars - total_chars - sep
            if remaining >= 20:
                clean_lines.append(line_no_url[: remaining - 1].rstrip() + "…")
            break

        clean_lines.append(line_no_url)
        total_chars += sep + len(line_no_url)
        if max_lines > 0 and len(clean_lines) >= max_lines:
            break

    return "\n".join(clean_lines).strip()


def extract_timeline_outlines(
    text: str,
    source: str = "wild",
) -> list[CleanedOutlineItem]:
    """从简介或置顶/高赞评论中提取时间戳目录（野生目录君）。"""
    if not text:
        return []

    items: list[CleanedOutlineItem] = []
    seen_seconds: set[float] = set()

    for match in OUTLINE_PATTERN.finditer(text):
        ts_str = match.group(1).strip()
        title = _clean_outline_title(match.group(2))
        seconds = parse_timestamp_to_seconds(ts_str)

        if seconds is not None and seconds not in seen_seconds and len(title) >= 2:
            seen_seconds.add(seconds)
            items.append(CleanedOutlineItem(seconds=seconds, title=title, source=source))

    items.sort(key=lambda x: x.seconds)
    return items


def is_sponsor_text(text: str) -> bool:
    """检测口播字幕段落是否属于商单/恰饭广告区间。"""
    if not text:
        return False
    compact = re.sub(r"\s+", "", text)
    return any(pattern.search(compact) is not None for pattern in SPONSOR_PATTERNS)


def _join_subtitle_pieces(pieces: Sequence[str]) -> str:
    """拼接同一段落的多条字幕：中文无缝衔接，相邻英文单词自动补空格。"""
    if not pieces:
        return ""
    result = pieces[0]
    for piece in pieces[1:]:
        if _ASCII_WORD_END_RE.search(result) and _ASCII_WORD_START_RE.search(piece):
            result = f"{result} {piece}"
        else:
            result = f"{result}{piece}"
    return result.strip()


def _merge_sponsor_ranges(
    paragraphs: Sequence[CleanedSubtitleParagraph],
    merge_gap: float = 3.0,
) -> list[tuple[float, float]]:
    """将连续的广告段落汇总为干净的 (start, end) 时间区间列表。"""
    ranges: list[tuple[float, float]] = []
    prev_was_sponsor = False

    for para in paragraphs:
        if not para.is_sponsor:
            prev_was_sponsor = False
            continue
        start_s = round(para.start_seconds, 2)
        end_s = round(max(para.start_seconds, para.end_seconds), 2)
        if ranges and prev_was_sponsor and (start_s - ranges[-1][1]) <= merge_gap:
            ranges[-1] = (ranges[-1][0], max(ranges[-1][1], end_s))
        else:
            ranges.append((start_s, end_s))
        prev_was_sponsor = True

    return ranges


def clean_and_merge_subtitles(
    raw_subtitles: Sequence[RawSubtitleItem],
    max_pause_gap: float = 1.0,
    max_paragraph_duration: float = 25.0,
    max_paragraph_chars: int = 120,
) -> tuple[list[CleanedSubtitleParagraph], list[tuple[float, float]]]:
    """字幕智能清洗、段落合并与口播商单区间检测。

    1. 清除口头禅、填充词、前后多余空格；
    2. 将短促单行字幕按自然停顿（时间差 > max_pause_gap）与长度重组成连贯段落；
    3. 计算段落信息密度打分并标记 `is_sponsor`；
    4. 返回 `(paragraphs, sponsor_ranges)`。
    """
    if not raw_subtitles:
        return [], []

    paragraphs: list[CleanedSubtitleParagraph] = []
    curr_start: float = 0.0
    curr_end: float = 0.0
    curr_texts: list[str] = []

    def flush_paragraph() -> None:
        if not curr_texts:
            return
        combined_text = _join_subtitle_pieces(curr_texts)
        clean_text = FILLER_WORDS_PATTERN.sub("", combined_text).strip()
        if len(clean_text) >= 2:
            score = 1.0
            if any(ch in clean_text for ch in "？?！!"):
                score += 0.5
            if any(w in clean_text for w in ("但是", "其实", "关键", "核心", "原理", "方法", "原因")):
                score += 0.8
            sponsor = is_sponsor_text(clean_text) or is_sponsor_text(combined_text)
            paragraphs.append(
                CleanedSubtitleParagraph(
                    start_seconds=curr_start,
                    end_seconds=max(curr_start, curr_end),
                    text=clean_text,
                    density_score=round(score, 2),
                    is_sponsor=sponsor,
                )
            )
        curr_texts.clear()

    for item in raw_subtitles:
        raw_text = (item.content or "").strip()
        if not raw_text:
            continue

        item_start = float(item.start)
        item_end = max(item_start, float(item.end))

        if not curr_texts:
            curr_start = item_start
            curr_end = item_end
            curr_texts.append(raw_text)
            continue

        gap = item_start - curr_end
        paragraph_duration = item_end - curr_start
        char_count = sum(len(t) for t in curr_texts)

        if (
            gap > max_pause_gap
            or paragraph_duration > max_paragraph_duration
            or char_count > max_paragraph_chars
        ):
            flush_paragraph()
            curr_start = item_start

        curr_texts.append(raw_text)
        curr_end = item_end

    flush_paragraph()
    sponsor_ranges = _merge_sponsor_ranges(paragraphs)
    return paragraphs, sponsor_ranges


def merge_subtitle_paragraphs(
    raw_subtitles: Sequence[RawSubtitleItem],
    max_pause_gap: float = 1.0,
    max_paragraph_duration: float = 25.0,
    max_paragraph_chars: int = 120,
) -> list[CleanedSubtitleParagraph]:
    """向后兼容便捷封装：仅返回清洗合并后的字幕段落列表。"""
    paragraphs, _ = clean_and_merge_subtitles(
        raw_subtitles,
        max_pause_gap=max_pause_gap,
        max_paragraph_duration=max_paragraph_duration,
        max_paragraph_chars=max_paragraph_chars,
    )
    return paragraphs


__all__ = [
    "AD_KEYWORDS",
    "AD_LINE_PATTERN",
    "URL_PATTERN",
    "OUTLINE_PATTERN",
    "OUTLINE_TITLE_STRIP_LEFT",
    "OUTLINE_TITLE_STRIP_RIGHT",
    "FILLER_WORDS_PATTERN",
    "SPONSOR_PATTERNS",
    "parse_timestamp_to_seconds",
    "clean_description",
    "extract_timeline_outlines",
    "is_sponsor_text",
    "clean_and_merge_subtitles",
    "merge_subtitle_paragraphs",
]
