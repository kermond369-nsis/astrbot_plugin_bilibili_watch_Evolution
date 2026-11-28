"""帧缓存查询与历史帧目录回收。"""

from __future__ import annotations

import json
from pathlib import Path


def _find_in_thumbs(
    root: Path,
    target: float,
    tol: float,
) -> tuple[Path, float, float] | None:
    """在 sample_meta.json + thumbs/ 中查找最接近 target 的帧，返回 (path, ts, diff)。"""
    meta_path = root / "sample_meta.json"
    thumb_dir = root / "thumbs"
    if not meta_path.exists() or not thumb_dir.exists():
        return None
    try:
        data = json.loads(meta_path.read_text(encoding="utf-8"))
        thumb_fps = float(data.get("thumb_fps") or 0.0)
    except Exception:
        return None
    if thumb_fps <= 0:
        return None

    thumbs = sorted(thumb_dir.glob("*.jpg"))
    if not thumbs:
        return None

    best_path: Path | None = None
    best_time = 0.0
    best_diff = float("inf")
    for i, path in enumerate(thumbs):
        ts = round(i / thumb_fps, 2)
        diff = abs(ts - target)
        if diff < best_diff:
            best_diff = diff
            best_path = path
            best_time = ts

    if best_path is not None and best_diff <= tol:
        return (best_path, best_time, best_diff)
    return None


def _find_in_videoshot(
    root: Path,
    target: float,
    tol: float,
) -> tuple[Path, float, float] | None:
    """在 videoshot 元数据缓存中查找最接近 target 的瓦片帧，返回 (path, ts, diff)。"""
    vs_dir = root / "videoshot"
    meta_candidates = [vs_dir / "videoshot_meta.json", root / "videoshot_meta.json"]
    meta_path = next((p for p in meta_candidates if p.exists()), None)
    if meta_path is None:
        return None

    try:
        data = json.loads(meta_path.read_text(encoding="utf-8"))
    except Exception:
        return None

    frames = data.get("frames") if isinstance(data, dict) else None
    if not isinstance(frames, list) or not frames:
        return None

    best_path: Path | None = None
    best_time = 0.0
    best_diff = float("inf")
    for item in frames:
        if not isinstance(item, dict):
            continue
        raw_time = item.get("time")
        if raw_time is None:
            continue
        try:
            ts = float(raw_time)
        except (TypeError, ValueError):
            continue

        file_name = item.get("file")
        raw_path = item.get("path")
        cand_path: Path | None = None
        if file_name:
            cand_path = vs_dir / str(file_name)
            if not cand_path.exists():
                cand_path = meta_path.parent / str(file_name)
        elif raw_path:
            cand_path = Path(str(raw_path))
        if cand_path is None or not cand_path.exists():
            continue

        diff = abs(ts - target)
        if diff < best_diff:
            best_diff = diff
            best_path = cand_path
            best_time = round(ts, 2)

    if best_path is not None and best_diff <= tol:
        return (best_path, best_time, best_diff)
    return None


def find_cached_frame(
    workdir: Path,
    target_seconds: float,
    tolerance: float = 2.0,
) -> tuple[Path, float] | None:
    """在本地采样缓存目录中查找最接近 target_seconds 的帧（同时支持 thumbs 与 videoshot）。"""
    root = Path(workdir)
    if not root.exists():
        return None

    target = float(target_seconds)
    tol = max(0.0, float(tolerance))

    thumb_hit = _find_in_thumbs(root, target, tol)
    vs_hit = _find_in_videoshot(root, target, tol)

    if thumb_hit is None and vs_hit is None:
        return None
    if thumb_hit is not None and vs_hit is None:
        return (thumb_hit[0], thumb_hit[1])
    if vs_hit is not None and thumb_hit is None:
        return (vs_hit[0], vs_hit[1])

    # 两者都命中时选误差更小者；误差相等优先清晰度更高的 thumbs
    assert thumb_hit is not None and vs_hit is not None
    if thumb_hit[2] <= vs_hit[2]:
        return (thumb_hit[0], thumb_hit[1])
    return (vs_hit[0], vs_hit[1])


def cleanup_old_frames(root: Path, keep_key: str, max_dirs: int = 8) -> None:
    """只保留最近少量视频的帧缓存目录，始终保留 keep_key，避免磁盘无限增长。"""
    root = Path(root)
    if not root.exists():
        return
    dirs = [d for d in root.iterdir() if d.is_dir()]
    dirs.sort(key=lambda d: d.stat().st_mtime, reverse=True)

    max_dirs = max(1, int(max_dirs))
    has_keep = any(d.name == keep_key for d in dirs)
    other_budget = max(0, max_dirs - (1 if has_keep else 0))

    kept_others = 0
    for d in dirs:
        if d.name == keep_key:
            continue
        if kept_others < other_budget:
            kept_others += 1
            continue
        for path in sorted(d.rglob("*"), reverse=True):
            try:
                path.unlink() if path.is_file() else path.rmdir()
            except Exception:
                pass
        try:
            d.rmdir()
        except Exception:
            pass


__all__ = [
    "find_cached_frame",
    "cleanup_old_frames",
]
