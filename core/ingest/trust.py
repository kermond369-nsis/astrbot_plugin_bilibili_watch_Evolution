"""证据可信度与专有名词实体锚点提取（Ingest Trust）。

纯函数、零网络/零外部 IO 依赖：
1. `extract_entities`: 提取标题/标签/评论区的 3-gram 专有名词锚点；
2. `assess_subtitle_trust`: 评估字幕来源与主题一致性（拦截错配 AI 字幕，豁免音乐/舞蹈分区与标签）；
3. `summarize_comment_entities`: 提炼评论区高频实体词用于主题兜底。
"""

from __future__ import annotations

import re
from collections import Counter
from typing import Iterable, Sequence

from core.models import (
    RawComment,
    RawVideoMeta,
    SubtitleTrack,
    SubtitleTrust,
)

CJK_RE = re.compile(r"[\u4e00-\u9fff]")

# 高频虚词：由这些字组成的 3-gram 不作为「专有名词锚点」
STOP_CHARS: set[str] = set(
    "的了是在我你他她它们这那个一不有和就都而及与着或一个上中下也为以对到说会要可以没有我们你们他们"
    "什么怎么这个那个就是然后但是因为所以如果还是已经可能自己现在知道觉得时候一样不是很多比较一下出来"
    "起来过去回来里外前后中边儿么呢吧啊哦呀嘛哈很太更最又再才只也还"
)

# 常见但无区分度的 3-gram（避免「的时候」这类词把错配字幕误判成正常）
NOISE_GRAMS: set[str] = {
    "的时候", "有没有", "为什么", "不知道", "一样的", "我觉得", "这个视", "个视频",
    "什么的", "真的是", "可以的", "就是说", "然后呢", "还是说", "这样的", "那样的",
    "一下子", "一会儿", "可能是", "应该是", "不会的", "对不对", "怎么办", "怎么回事",
    "看这个", "看一下", "这个问", "个问题", "大家的", "大家好", "今天给", "天给大",
}

# 音乐/舞蹈类不做 AI 字幕主题错配拦截（歌词与标题天然低重合）
MUSIC_TAGS: tuple[str, ...] = (
    "音乐", "翻唱", "原创曲", "演奏", "舞蹈", "宅舞", "街舞", "lyrics", "vocaloid",
)
_MUSIC_ASCII_RE = re.compile(r"(?<![a-z])(?:mv|amv|gmv)(?![a-z])", re.IGNORECASE)


def _cjk_grams(text: str, n: int) -> list[str]:
    chars = "".join(CJK_RE.findall(text or ""))
    return [chars[i : i + n] for i in range(max(0, len(chars) - n + 1))]


def _is_noise_gram(gram: str) -> bool:
    return gram in NOISE_GRAMS or all(ch in STOP_CHARS for ch in gram)


def _is_music_or_dance(meta: RawVideoMeta) -> bool:
    """检查分区名 `meta.tname` 与标签 `meta.tags` 是否属于音乐/舞蹈/翻唱/MV 类目。"""
    parts = [meta.tname or "", *(meta.tags or ())]
    haystack = " ".join(parts).lower()
    if any(tag in haystack for tag in MUSIC_TAGS):
        return True
    return _MUSIC_ASCII_RE.search(haystack) is not None


def extract_entities(
    meta: RawVideoMeta,
    comments: Sequence[RawComment] = (),
    max_items: int = 24,
) -> list[str]:
    """抽取视频的「专有名词锚点」：标题/标签里的 3-gram（权重 3）+ 评论区重复出现的 3-gram。"""
    counter: Counter[str] = Counter()
    for text in [meta.title, *(meta.tags or ())]:
        for gram in _cjk_grams(text, 3):
            if not _is_noise_gram(gram):
                counter[gram] += 3
    for comment in comments:
        for gram in _cjk_grams(comment.content, 3):
            if not _is_noise_gram(gram):
                counter[gram] += 1
    entities = [
        gram for gram, score in counter.most_common(max_items * 2) if score >= 2
    ]
    return entities[:max_items]


def assess_subtitle_trust(
    track: SubtitleTrack | None,
    meta: RawVideoMeta,
    comments: Sequence[RawComment] = (),
) -> SubtitleTrust:
    """评估字幕可信度：

    - official：官方人工字幕，直接可信；
    - ok：音乐/舞蹈豁免、ASR 正常转录、或与标题/标签/评论共享专有名词锚点；
    - weak：AI/ASR 字幕暂无强反证，仅作参考、需与画面交叉印证；
    - suspect：AI 字幕字数充足且与视频专有名词零交集，高度疑似错配，剔除不进入事实材料；
    - none：未获取到有效字幕。
    """
    if track is None or not track.items:
        return SubtitleTrust(level="none", reasons=["未获取到字幕"])

    text = "".join(item.content for item in track.items)
    if track.source == "official":
        return SubtitleTrust(level="official", reasons=["官方人工字幕"])

    if _is_music_or_dance(meta):
        return SubtitleTrust(level="ok", reasons=["音乐/舞蹈类视频，不做字幕主题拦截"])

    entities = extract_entities(meta, comments)
    hits = [entity for entity in entities if entity in text]
    chars = len(CJK_RE.findall(text))

    if track.source == "asr":
        if hits:
            return SubtitleTrust(
                level="ok",
                reasons=[f"ASR 转录与标题/评论共享 {len(hits)} 个专有名词锚点"],
                entity_hits=hits,
            )
        if len(entities) >= 6 and chars >= 250:
            return SubtitleTrust(
                level="weak",
                reasons=[
                    "ASR 转录来自本视频音轨，但与标题/标签/评论无专有名词交集，音轨内容可能与画面无关"
                ],
            )
        return SubtitleTrust(level="ok", reasons=["来自本视频音轨的 ASR 转录"])

    if hits:
        return SubtitleTrust(
            level="ok",
            reasons=[f"AI 字幕与标题/评论共享 {len(hits)} 个专有名词锚点"],
            entity_hits=hits,
        )
    if len(entities) >= 6 and chars >= 250:
        return SubtitleTrust(
            level="suspect",
            reasons=[
                f"AI 字幕 {chars} 字，与标题/标签/评论的 {len(entities)} 个专有名词零交集，疑似与画面无关",
            ],
        )
    return SubtitleTrust(
        level="weak",
        reasons=["AI 字幕，未找到可交叉验证的专有名词，仅作参考"],
    )


def summarize_comment_entities(
    comments: Iterable[RawComment],
    limit: int = 6,
) -> list[str]:
    """提取在多条评论中重复出现的 3-gram 实体词。"""
    counter: Counter[str] = Counter()
    for comment in comments:
        for gram in set(_cjk_grams(comment.content, 3)):
            if not _is_noise_gram(gram):
                counter[gram] += 1
    return [gram for gram, count in counter.most_common(limit) if count >= 2]


__all__ = [
    "CJK_RE",
    "STOP_CHARS",
    "NOISE_GRAMS",
    "MUSIC_TAGS",
    "extract_entities",
    "assess_subtitle_trust",
    "summarize_comment_entities",
]
