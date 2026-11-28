"""字幕/ASR 原文磁盘缓存与检索（TranscriptStore）。

支持按 (bvid, cid) 隔离多 P 原文缓存，提供 `{bvid}.json` 兼容回退及 `find_any(bvid)` 多 P 扫描兜底。
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from pathlib import Path


@dataclass
class TranscriptLine:
    """单条带起止时间的原文台词。"""

    start: float
    end: float
    text: str


@dataclass
class TranscriptRecord:
    """单个视频分 P 的原文缓存记录。"""

    bvid: str
    title: str = ""
    source: str = "none"  # official | ai | asr | none
    trust: str = "none"   # official | ok | weak | suspect | none
    duration: float = 0.0
    lines: list[TranscriptLine] = field(default_factory=list)
    updated_at: float = 0.0
    cid: int = 0
    origins: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        data: dict = {
            "bvid": self.bvid,
            "title": self.title,
            "source": self.source,
            "trust": self.trust,
            "duration": self.duration,
            "updated_at": self.updated_at,
            "lines": [[line.start, line.end, line.text] for line in self.lines],
        }
        if self.cid:
            data["cid"] = int(self.cid)
        if self.origins:
            data["origins"] = list(dict.fromkeys(str(o) for o in self.origins if o))
        return data

    @classmethod
    def from_dict(cls, data: dict) -> TranscriptRecord:
        lines = [
            TranscriptLine(start=float(row[0]), end=float(row[1]), text=str(row[2]))
            for row in data.get("lines") or []
            if isinstance(row, (list, tuple)) and len(row) >= 3
        ]
        raw_origins = data.get("origins") or []
        origins = [str(o) for o in raw_origins if o] if isinstance(raw_origins, list) else []
        return cls(
            bvid=str(data.get("bvid") or ""),
            title=str(data.get("title") or ""),
            source=str(data.get("source") or "none"),
            trust=str(data.get("trust") or "none"),
            duration=float(data.get("duration") or 0.0),
            lines=lines,
            updated_at=float(data.get("updated_at") or 0.0),
            cid=int(data.get("cid") or 0),
            origins=origins,
        )


class TranscriptStore:
    """按 (bvid, cid) 落盘的字幕/ASR 原文存储与关键词/时间段检索器。"""

    def __init__(self, root: Path, ttl_hours: int = 72, max_entries: int = 200):
        self.root = Path(root)
        self.ttl_seconds = max(1, int(ttl_hours)) * 3600
        self.max_entries = max(1, int(max_entries))

    @staticmethod
    def _safe_bvid(bvid: str) -> str:
        return "".join(ch for ch in (bvid or "") if ch.isalnum() or ch in "-_") or "unknown"

    def _path(self, bvid: str, cid: int = 0) -> Path:
        safe = self._safe_bvid(bvid)
        cid_int = int(cid or 0)
        if cid_int > 0:
            return self.root / f"{safe}_{cid_int}.json"
        return self.root / f"{safe}.json"

    def save(self, record: TranscriptRecord, cid: int = 0) -> None:
        if not record.bvid or not record.lines:
            return
        self.root.mkdir(parents=True, exist_ok=True)
        record.updated_at = time.time()
        effective_cid = int(cid or record.cid or 0)
        if effective_cid > 0:
            record.cid = effective_cid
        path = self._path(record.bvid, effective_cid)

        # 合并既有来源会话列表（避免覆盖已有 origins）
        if path.exists():
            existing = self._read_path(path)
            if existing and existing.origins:
                merged_origins = list(dict.fromkeys([*existing.origins, *record.origins]))
                record.origins = merged_origins[-16:]

        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(record.to_dict(), ensure_ascii=False), encoding="utf-8")
        tmp.replace(path)
        self.cleanup()

    def _read_path(self, path: Path) -> TranscriptRecord | None:
        if not path.exists():
            return None
        try:
            record = TranscriptRecord.from_dict(json.loads(path.read_text(encoding="utf-8")))
        except Exception:
            return None
        if self.ttl_seconds and time.time() - record.updated_at > self.ttl_seconds:
            path.unlink(missing_ok=True)
            return None
        return record

    def get(self, bvid: str, cid: int = 0) -> TranscriptRecord | None:
        """读取指定 (bvid, cid) 的原文缓存；指定 cid 未命中时回退兼容 `{bvid}.json`。"""
        cid_int = int(cid or 0)
        if cid_int > 0:
            cid_path = self._path(bvid, cid_int)
            if cid_path.exists():
                return self._read_path(cid_path)
        return self._read_path(self._path(bvid, 0))

    def find_any(self, bvid: str) -> TranscriptRecord | None:
        """未指定 cid 时，先查 `{bvid}.json`，再按最近修改时间扫描 `{bvid}_*.json`（支持多 P）。"""
        direct = self.get(bvid, cid=0)
        if direct is not None:
            return direct
        if not bvid or not self.root.exists():
            return None
        safe = self._safe_bvid(bvid)
        candidates = sorted(
            self.root.glob(f"{safe}_*.json"),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
        prefix = f"{safe}_"
        for cand in candidates:
            suffix = cand.stem[len(prefix) :]
            if not suffix.isdigit():
                continue
            rec = self._read_path(cand)
            if rec is not None:
                return rec
        return None

    def has(self, bvid: str, cid: int = 0) -> bool:
        return self.get(bvid, cid=cid) is not None

    def search(
        self,
        bvid: str,
        keyword: str = "",
        start: float = 0.0,
        end: float | None = None,
        limit: int = 30,
        cid: int = 0,
    ) -> list[TranscriptLine]:
        record = self.get(bvid, cid=cid)
        if record is None and int(cid or 0) == 0:
            record = self.find_any(bvid)
        if not record:
            return []
        end_val = float(end) if end is not None else float("inf")
        kw = (keyword or "").strip().lower()
        hits: list[TranscriptLine] = []
        for line in record.lines:
            if line.end < start or line.start > end_val:
                continue
            if kw and kw not in line.text.lower():
                continue
            hits.append(line)
            if len(hits) >= max(1, int(limit)):
                break
        return hits

    def cleanup(self) -> None:
        if not self.root.exists():
            return
        now = time.time()
        files = sorted(self.root.glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True)
        for index, path in enumerate(files):
            expired = self.ttl_seconds and now - path.stat().st_mtime > self.ttl_seconds
            if expired or index >= self.max_entries:
                path.unlink(missing_ok=True)


__all__ = [
    "TranscriptLine",
    "TranscriptRecord",
    "TranscriptStore",
]
