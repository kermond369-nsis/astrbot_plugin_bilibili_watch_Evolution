"""评论区提纯、附图精选、关联视频号与文字轴挖掘（Ingest Comments）。

纯函数、零网络/零外部 IO 依赖：
1. `clean_comments`: 分离 UP 主置顶评论（完整保留 `pictures`）并过滤广告/复读/灌水；
2. `select_comment_images`: 置顶配装/轴图最高优先，其次高赞（`like >= 10`）且足够清晰的非表情包大图；
3. `extract_linked_bvids`: 从简介与置顶/热评提取跨视频引用的 BV 号（排除自身 `meta.bvid`）；
4. `mine_axis_comments`: 挖掘观众文字轴/高信息原文，默认 `skip_pinned=True` 杜绝置顶内容被误标成 B 档观众，
   `strict=True` 时提高门槛避免非游戏视频的 0 赞随机评论污染提示词。
"""

from __future__ import annotations

import re
from dataclasses import replace
from typing import Sequence

from core.ingest.text import AD_KEYWORDS
from core.models import CommentEvidence, CommentImage, RawComment, RawVideoMeta

BVID_RE = re.compile(r"(?<![0-9A-Za-z])(BV[0-9A-Za-z]{10})(?![0-9A-Za-z])")
TIMECODE_RE = re.compile(r"(?:^|[^\d])((?:\d{1,2}:)?\d{1,2}:\d{2})(?!\d)")
NUM_RE = re.compile(r"\d+(?:\.\d+)?")

TRIVIAL_COMMENTS: tuple[str, ...] = (
    "第一", "打卡", "来了", "前排", "沙发", "哈哈哈哈", "草", "占座", "先赞后看",
)

AXIS_KEYWORDS: tuple[str, ...] = (
    "轴", "文字轴", "选牌", "起手", "开局", "循环", "顺序", "费用", "减费", "auto", "自动",
    "阶段", "转阶段", "凹", "秒", "球", "车白", "一刀", "两刀", "作业", "轴图",
)

# 观众「让 AI 生成轴」的请求不是轴本身，不能当证据
REQUEST_PATTERNS: tuple[str, ...] = (
    "帮我", "帮忙", "生成一份", "生成一个", "写一份", "总结一下", "整理一下", "求个",
)
AI_ADDRESS: tuple[str, ...] = (
    "deepseek", "chatgpt", "gpt", "claude", "gemini", "ai", "豆包", "kimi",
)


def clean_comments(
    raw_comments: Sequence[RawComment],
    max_count: int = 12,
    min_length: int = 4,
) -> tuple[RawComment | None, list[str]]:
    """评论区深度清洗：

    1. 分离并完整保留 UP 置顶评论（包括 `pictures` 与空文本纯图置顶）；
    2. 剔除营销号、广告词、无营养刷屏（如“第一”、“前排”、“打卡”）；
    3. 提取具有观点代表性的观众精选评论（按前 30 字去重）。
    """
    pinned_comment: RawComment | None = None
    curated_comments: list[str] = []
    seen_texts: set[str] = set()

    for comment in raw_comments:
        text = (comment.content or "").strip()

        # 置顶评论优先独立提取（即使纯图无文字也完整保留 pictures）
        if comment.pinned:
            if pinned_comment is None and (text or comment.pictures):
                pinned_comment = comment
            continue

        if len(curated_comments) >= max_count:
            continue

        if not text or len(text) < min_length:
            continue
        if any(text == p for p in TRIVIAL_COMMENTS):
            continue
        if any(kw in text.lower() for kw in AD_KEYWORDS):
            continue

        text_signature = text[:30]
        if text_signature in seen_texts:
            continue
        seen_texts.add(text_signature)

        curated_comments.append(f"{comment.uname}（赞 {comment.like}）：{text}")

    return pinned_comment, curated_comments


def _normalize_image_url(url: str) -> str:
    cleaned = (url or "").strip()
    if cleaned.startswith("//"):
        cleaned = f"https:{cleaned}"
    elif cleaned.startswith("http://"):
        cleaned = "https://" + cleaned[len("http://") :]
    return cleaned


def _is_substantial_image(img: CommentImage) -> bool:
    """过滤表情包/小图标，保留足够清晰的配装表/参数表/实测截图。"""
    url = (img.url or "").strip()
    if not url:
        return False
    width_ok = img.width == 0 or img.width >= 400
    height_ok = img.height == 0 or img.height >= 300
    return width_ok and height_ok


INFORMATIVE_IMAGE_KEYWORDS: tuple[str, ...] = (
    "配置", "参数", "价格", "报价", "榜单", "排名", "评分", "测试", "实测", "跑分",
    "对比", "数据", "图表", "表格", "规格", "架构", "显存", "功率", "功耗", "温度",
    "帧率", "代码", "截图", "面板", "练度", "配装", "专武", "星级", "作业", "文字轴",
    "时间轴", "轴图", "起手", "选牌", "循环", "留费", "凹点", "一刀", "两刀", "总力战",
    "大决战", "汇总", "总结", "整理", "拆解", "原理", "评测", "测评", "清单", "教程",
    "模型", "版本", "攻略", "补充", "勘误", "纠正", "参考", "详见", "原图",
)

_IMAGE_METRIC_RE = re.compile(
    r"(?:[¥$￥]\s*\d|\d+(?:\.\d+)?\s*(?:gb|tb|mb|kb|w|hz|khz|mhz|ghz|fps|ms|%|元|万|块|层|阶|星|分)|专[一二三123])",
    re.IGNORECASE,
)


def is_informative_comment_for_image(comment: RawComment, img: CommentImage) -> bool:
    """判断非置顶评论附图是否携带实质信息（屏蔽热评纯表情包/玩梗/AI 换脸图）。"""
    if comment.pinned or img.pinned:
        return True

    text = (comment.content or "").strip()
    # 纯图无文字或极短玩梗评论在 B 站热评区几乎全是表情包/梗图
    if len(text) < 8:
        return False

    lowered = text.lower()
    has_kw = any(kw in lowered for kw in INFORMATIVE_IMAGE_KEYWORDS)
    has_tc = bool(TIMECODE_RE.search(text))
    has_metric = bool(_IMAGE_METRIC_RE.search(text))
    if not (has_kw or has_tc or has_metric):
        return False

    # 接近 1:1 正方形且文案很短的通常是高分辨率梗图/表情包，要求命中明确数据/榜单/配装词
    if img.width > 0 and img.height > 0:
        ratio = img.width / max(1, img.height)
        if 0.78 <= ratio <= 1.28 and len(text) < 16 and not (has_tc or has_metric):
            return False

    return True


def select_comment_images(
    raw_comments: Sequence[RawComment],
    max_images: int = 6,
) -> list[CommentImage]:
    """精选评论区高价值附带图片（置顶最高优先，其次带实质信息的高赞大图，按 URL 去重）。

    规则：
    1. 优先采集所有 `pinned=True` 评论中的有效大图（如 UP 主置顶练度/配装截图，纯图也保留）；
    2. 剩余名额从 `like >= 10` 且正文含实质信息线索（参数/榜单/配装/时间轴/数据等）的非置顶评论
       按点赞降序采集有效大图，自动过滤热评区纯表情包/梗图/AI 换脸图；
    3. 过滤已知分辨率小于 `400×300` 的小表情包/贴纸（未知尺寸 0 放行）；
    4. 按归一化 URL 去重，最多返回 `max_images` 张。
    """
    if max_images <= 0 or not raw_comments:
        return []

    selected: list[CommentImage] = []
    seen_urls: set[str] = set()

    def collect_from(comment: RawComment, *, require_informative: bool = False) -> None:
        for img in comment.pictures or ():
            if len(selected) >= max_images:
                return
            if not _is_substantial_image(img):
                continue
            if require_informative and not is_informative_comment_for_image(comment, img):
                continue
            norm_url = _normalize_image_url(img.url)
            if not norm_url or norm_url in seen_urls:
                continue
            seen_urls.add(norm_url)
            selected.append(
                replace(
                    img,
                    url=f"https:{img.url.strip()}" if img.url.strip().startswith("//") else img.url.strip(),
                    author=img.author or comment.uname,
                    pinned=bool(img.pinned or comment.pinned),
                    like=img.like if img.like > 0 else comment.like,
                )
            )

    # 1. 置顶评论附带图绝对优先（不要求文字）
    for comment in raw_comments:
        if comment.pinned:
            collect_from(comment, require_informative=False)
            if len(selected) >= max_images:
                return selected

    # 2. 其余高赞评论（like >= 10）仅在正文具实质信息线索时补充，避免梗图污染视觉拼板
    high_like_comments = sorted(
        (c for c in raw_comments if not c.pinned and c.like >= 10 and c.pictures),
        key=lambda c: c.like,
        reverse=True,
    )
    for comment in high_like_comments:
        collect_from(comment, require_informative=True)
        if len(selected) >= max_images:
            break

    return selected


def extract_linked_bvids(
    meta: RawVideoMeta,
    raw_comments: Sequence[RawComment],
    *,
    max_comments: int = 10,
    max_items: int = 8,
) -> list[str]:
    """从视频简介及置顶/前排评论中提取关联参考 BV 号（自动排除当前视频自身 BV 号）。"""
    if max_items <= 0:
        return []

    self_bvid = (meta.bvid or "").strip()
    found: list[str] = []
    seen: set[str] = set()

    def scan(text: str) -> None:
        if not text:
            return
        for match in BVID_RE.finditer(text):
            bvid = match.group(1)
            if bvid == self_bvid or bvid in seen:
                continue
            seen.add(bvid)
            found.append(bvid)
            if len(found) >= max_items:
                return

    # 1. 视频简介
    scan(meta.desc)
    if len(found) >= max_items:
        return found

    # 2. 置顶评论（含楼中楼）
    for comment in raw_comments:
        if not comment.pinned:
            continue
        scan(comment.content)
        for reply in comment.replies or ():
            scan(reply)
            if len(found) >= max_items:
                return found
        if len(found) >= max_items:
            return found

    # 3. 前 max_comments 条非置顶热评（含楼中楼）
    non_pinned = [c for c in raw_comments if not c.pinned][:max_comments]
    for comment in non_pinned:
        scan(comment.content)
        for reply in comment.replies or ():
            scan(reply)
            if len(found) >= max_items:
                return found
        if len(found) >= max_items:
            return found

    return found


def mine_axis_comments(
    comments: Sequence[RawComment],
    existing_entities: Sequence[str] = (),
    max_items: int = 3,
    max_chars: int = 1200,
    *,
    skip_pinned: bool = True,
    strict: bool = False,
) -> list[CommentEvidence]:
    """从评论区挖掘「文字轴 / 配队 / 时间点」等高信息原文。

    - `skip_pinned=True`（默认）：跳过置顶评论，避免 UP 主官方置顶文本被重复塞入
      并误标为“B 档观众补充”；
    - `strict=True`（非游戏视频）：要求 `score >= 6.0` 且 (`like >= 5` 或 `len(timecodes) >= 3`)，
      过滤 AI 资讯/泛知识视频下 0 赞随机长评论的噪音。
    """
    if max_items <= 0 or not comments:
        return []

    scored: list[tuple[float, CommentEvidence]] = []
    for comment in comments:
        if skip_pinned and comment.pinned:
            continue

        text = (comment.content or "").strip()
        if len(text) < 30:
            continue

        lowered = text.lower()
        # 过滤「帮我生成一份轴」类 AI 求助评论
        if any(pattern in lowered for pattern in REQUEST_PATTERNS) and any(
            name in lowered for name in AI_ADDRESS
        ):
            continue

        axis_hits = [kw for kw in AXIS_KEYWORDS if kw in lowered]
        numbers = NUM_RE.findall(text)
        timecodes = TIMECODE_RE.findall(text)
        entity_hits = [entity for entity in existing_entities if entity in text]

        score = 0.0
        score += 2.0 * len(axis_hits)
        score += 0.8 * len(timecodes)
        score += min(4.0, len(numbers) / 6)
        score += 0.6 * len(entity_hits)
        score += min(2.0, len(text) / 200)
        if "轴" in lowered:
            score += 3.0

        if strict:
            if score < 6.0 or (comment.like < 5 and len(timecodes) < 3):
                continue
        else:
            if score < 3.5:
                continue

        reason_bits: list[str] = []
        if "轴" in lowered or any(kw in lowered for kw in ("选牌", "起手", "循环", "顺序")):
            reason_bits.append("疑似文字轴")
        if timecodes or len(numbers) >= 6:
            reason_bits.append("时间点/数值密集")
        if entity_hits:
            reason_bits.append("含视频专有名词")

        scored.append(
            (
                score,
                CommentEvidence(
                    uname=comment.uname,
                    like=comment.like,
                    content=text[:max_chars],
                    reason="、".join(reason_bits) or "高信息评论",
                    is_up=bool(comment.pinned),
                ),
            )
        )

    scored.sort(key=lambda item: (item[0], item[1].like), reverse=True)
    return [item[1] for item in scored[:max_items]]


__all__ = [
    "BVID_RE",
    "TIMECODE_RE",
    "NUM_RE",
    "TRIVIAL_COMMENTS",
    "AXIS_KEYWORDS",
    "REQUEST_PATTERNS",
    "AI_ADDRESS",
    "INFORMATIVE_IMAGE_KEYWORDS",
    "clean_comments",
    "is_informative_comment_for_image",
    "select_comment_images",
    "extract_linked_bvids",
    "mine_axis_comments",
]
