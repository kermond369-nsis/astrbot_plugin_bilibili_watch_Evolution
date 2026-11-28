"""会话级材料记忆与追问管理中心（SessionStore）。

职责：
1. 维护每个会话最近看过的最多 5 条视频记忆（默认保留 30 分钟）；
2. 精准识别针对最近视频的自然语言追问与跨视频对比追问；
3. 为主模型组装追问上下文，并显式提示 bilibili_frame / bilibili_transcript / bilibili_up。
"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass, field

from core.models import CleanedVideoBundle

# 追问自然语言识别正则（避免过于宽泛的裸“多少”，覆盖单视频追问、细节复核与双视频对比）
FOLLOWUP_PATTERN = re.compile(
    r"(?:刚才|刚刚|上[个一]个?视频|这个视频|那条视频|视频[里中上的]|置顶|轴|配置|练度|台词|字幕|发布时间|"
    r"UP主|up主|讲了什么|说了什么|怎么打|对比|区别|哪个好|两个视频|上一个和这个|"
    r"截图|截一帧|看[一下]*图|看[一下]*帧|认一下|看清|放大|原图|表格|榜单|价格|参数|数据|"
    r"这[几个些]|那[几个些]|里面|原话|第几分|几分几秒|详细说说|展开说说|怎么看|怎看|靠谱吗|真的吗|总结)"
)

COMPARISON_PATTERN = re.compile(
    r"(?:对比|区别|哪个好|两个视频|上一个和这个)"
)

_BVID_IN_TEXT_RE = re.compile(r"\b(BV[0-9A-Za-z]{10})\b", re.IGNORECASE)


@dataclass
class SessionRecord:
    """单条会话视频观看记忆。"""

    umo: str
    bundle: CleanedVideoBundle
    digest: str
    created_at: float = field(default_factory=time.monotonic)
    frame_paths: list[str] = field(default_factory=list)


class SessionStore:
    """会话级多视频环形缓冲区与追问上下文拼装器。"""

    def __init__(
        self,
        ttl_seconds: int = 1800,
        max_entries: int = 100,
        max_per_session: int = 5,
    ):
        self.ttl = max(1, int(ttl_seconds))
        self.max_entries = max(1, int(max_entries))
        self.max_per_session = max(1, int(max_per_session))
        self._records: dict[str, list[SessionRecord]] = {}

    def put(
        self,
        umo: str,
        bundle: CleanedVideoBundle,
        digest: str,
        frame_paths: list[str] | None = None,
    ) -> None:
        self._cleanup()
        record = SessionRecord(
            umo=umo,
            bundle=bundle,
            digest=digest,
            created_at=time.monotonic(),
            frame_paths=list(frame_paths) if frame_paths else [],
        )
        history = self._records.get(umo, [])
        key = (
            (bundle.meta.bvid or "").upper(),
            int(getattr(bundle.meta, "cid", 0) or 0),
        )
        history = [
            item
            for item in history
            if (
                (item.bundle.meta.bvid or "").upper(),
                int(getattr(item.bundle.meta, "cid", 0) or 0),
            )
            != key
        ]
        history.insert(0, record)
        self._records[umo] = history[: self.max_per_session]
        self._evict_sessions()

    def list_session_videos(self, umo: str) -> list[SessionRecord]:
        """返回指定会话内未过期的最近观看视频列表（按最新到最旧排序）。"""
        history = self._records.get(umo)
        if not history:
            return []
        now = time.monotonic()
        alive = [r for r in history if now - r.created_at <= self.ttl]
        if not alive:
            self._records.pop(umo, None)
            return []
        if len(alive) != len(history):
            self._records[umo] = alive
        return list(alive)

    def get(self, umo: str, bvid: str = "") -> SessionRecord | None:
        records = self.list_session_videos(umo)
        if not records:
            return None
        target = (bvid or "").strip().split("?", 1)[0].upper()
        if target:
            for record in records:
                if (record.bundle.meta.bvid or "").upper() == target:
                    return record
            return None
        return records[0]

    def is_followup_message(
        self,
        umo: str,
        text: str,
        *,
        has_reply: bool = False,
        reply_window_seconds: float = 600.0,
    ) -> bool:
        """检查当前消息是否为针对会话内最近视频的自然追问。

        - 若用户引用了最近 10 分钟内发出的视频回复（`has_reply=True`），自动视为视频追问；
        - 否则按 `FOLLOWUP_PATTERN` 匹配自然追问词。
        """
        if not text or text.strip().startswith("/"):
            return False
        latest = self.get(umo)
        if not latest:
            return False
        if has_reply and (time.monotonic() - latest.created_at) <= max(1.0, float(reply_window_seconds)):
            return True
        return bool(FOLLOWUP_PATTERN.search(text))

    @staticmethod
    def is_comparison_message(text: str) -> bool:
        """检查消息是否表达跨视频对比意图。"""
        return bool(text and COMPARISON_PATTERN.search(text))

    @staticmethod
    def _match_record(records: list[SessionRecord], user_question: str) -> SessionRecord:
        if len(records) == 1 or not user_question:
            return records[0]

        bv_match = _BVID_IN_TEXT_RE.search(user_question)
        if bv_match:
            wanted_bv = bv_match.group(1).upper()
            for record in records:
                if (record.bundle.meta.bvid or "").upper() == wanted_bv:
                    return record

        q_lower = user_question.lower()
        up_hits = [
            record
            for record in records
            if len((record.bundle.meta.up_name or "").strip()) >= 2
            and record.bundle.meta.up_name.strip().lower() in q_lower
        ]
        if len(up_hits) == 1:
            return up_hits[0]

        if any(token in user_question for token in ("前一个视频", "第一个视频", "更早那个")):
            return records[1]

        return records[0]

    @staticmethod
    def _format_record_block(record: SessionRecord, label: str) -> list[str]:
        video = record.bundle.meta
        block = [
            f"【{label}：《{video.title}》（{video.bvid}，UP主：{video.up_name}）】",
            "<video_analysis_record>",
            record.digest,
            "</video_analysis_record>",
        ]
        if record.bundle.pinned_comment:
            block.append(
                f"【UP主置顶评论原文（{video.bvid}）】\n“{record.bundle.pinned_comment.content}”"
            )
        return block

    def build_followup_prompt(self, umo: str, user_question: str) -> str | None:
        """为追问场景组装即时上下文；支持多视频对比与三工具复核提示。"""
        records = self.list_session_videos(umo)
        if not records:
            return None

        tool_tip = (
            "如需核实具体时间点的画面或局部细节，可调用 `bilibili_frame` 工具；"
            "如需核对字幕/口播原话，可调用 `bilibili_transcript` 工具；"
            "如需查询该 UP 主主页信息、近期投稿或按昵称检索相关 UP 主，可调用 `bilibili_up` 工具。"
            "注意：若消息中出现“Image unavailable”或引用图片加载失败，通常是群聊图片/文转图附件下载失败，"
            "严禁凭空编造表格或图片内容；如需查看视频高清画面，请直接调用 `bilibili_frame` 工具。"
        )

        if len(records) >= 2 and self.is_comparison_message(user_question):
            latest, previous = records[0], records[1]
            lines: list[str] = []
            lines.extend(self._format_record_block(previous, "背景上下文（较早观看的视频）"))
            lines.append("")
            lines.extend(self._format_record_block(latest, "背景上下文（最新观看的视频）"))
            lines.extend(
                [
                    f"【用户对比追问】：{user_question}",
                    "请基于上述两份客观记录，逐项对比两个视频的核心差异与优缺点，给出清晰、简明、准确的结论，不输出多余寒暄。",
                    tool_tip,
                ]
            )
            return "\n".join(lines)

        record = self._match_record(records, user_question)
        lines = self._format_record_block(record, "背景上下文：视频结构化分析笔记")
        if len(records) >= 2:
            others = [
                f"《{r.bundle.meta.title}》({r.bundle.meta.bvid})"
                for r in records
                if r is not record
            ]
            if others:
                lines.append("【同会话其它近期视频】：" + "、".join(others))

        lines.extend(
            [
                f"【用户追问】：{user_question}",
                "请基于上述客观记录直接针对追问进行清晰、简明、准确的解答，不输出多余寒暄。",
                tool_tip,
            ]
        )
        return "\n".join(lines)

    def _evict_sessions(self) -> None:
        if len(self._records) > self.max_entries:
            oldest = sorted(
                self._records.items(),
                key=lambda kv: kv[1][0].created_at if kv[1] else 0.0,
            )
            for umo, _ in oldest[: len(self._records) - self.max_entries]:
                self._records.pop(umo, None)

    def _cleanup(self) -> None:
        now = time.monotonic()
        for umo in list(self._records.keys()):
            alive = [r for r in self._records[umo] if now - r.created_at <= self.ttl]
            if alive:
                self._records[umo] = alive
            else:
                self._records.pop(umo, None)
        self._evict_sessions()

    def list_recent(self, limit: int = 10) -> list[dict]:
        """最近看过的视频摘要（供 Web 设置页展示，不返回正文）。"""
        self._cleanup()
        now = time.monotonic()
        all_records = [r for history in self._records.values() for r in history]
        all_records.sort(key=lambda r: r.created_at, reverse=True)
        items: list[dict] = []
        for record in all_records[: max(1, int(limit))]:
            meta = record.bundle.meta
            items.append(
                {
                    "umo": record.umo,
                    "bvid": meta.bvid,
                    "title": meta.title,
                    "up_name": meta.up_name,
                    "duration": meta.duration,
                    "gameplay": bool(getattr(record.bundle, "gameplay", False)),
                    "digest_chars": len(record.digest or ""),
                    "age_seconds": int(now - record.created_at),
                }
            )
        return items


__all__ = [
    "FOLLOWUP_PATTERN",
    "COMPARISON_PATTERN",
    "SessionRecord",
    "SessionStore",
]
