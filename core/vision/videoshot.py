"""B 站原生 videoshot 预览雪碧图与 pvdata 时间索引采样（零 ffmpeg / 零视频流带宽）。

v2.0 升级：
1. parse_pvdata_timestamps：解析 B 站 >H 大端 uint16 二进制 pvdata，并规范化首部重复 [0, 0, ...]；
2. 索引三级回退：videoshot.index -> pvdata_url 二进制索引 -> 尾张雪碧图逆向扫描去黑边兜底；
3. 落盘 videoshot_meta.json，支持后续单帧缓存复用（cache.find_cached_frame）。
"""

from __future__ import annotations

import io
import json
import struct
from pathlib import Path
from typing import Sequence

from astrbot.api import logger

from core.models import Sample, SamplingResult
from core.vision.selector import is_blank_or_solid_frame


def _vs_attr(obj, key: str, default):
    if isinstance(obj, dict):
        return obj.get(key, default)
    return getattr(obj, key, default)


def _normalize_videoshot_url(url: str) -> str:
    raw = str(url or "").strip()
    if raw.startswith("//"):
        return "https:" + raw
    return raw


def _is_allowed_url(url: str) -> bool:
    return isinstance(url, str) and url.startswith(("http://", "https://"))


def _dedupe_leading_zeros(values: Sequence[int | float]) -> list[float]:
    """合并 B 站 videoshot 常见的重复前导 0（如 [0, 0, 5, 12] -> [0, 5, 12]）。"""
    items = [float(v) for v in values]
    while len(items) >= 2 and items[0] == 0.0 and items[1] == 0.0:
        items.pop(0)
    return items


def parse_pvdata_timestamps(raw: bytes) -> list[int]:
    """解析 B 站 videoshot pvdata 二进制索引（>H 大端无符号 16 位秒数），并去除重复前导 0。"""
    if not raw or len(raw) < 2:
        return []
    usable = len(raw) - (len(raw) % 2)
    count = usable // 2
    values = list(struct.unpack(f">{count}H", raw[:usable]))
    return [int(v) for v in _dedupe_leading_zeros(values)]


def _is_blank_tile_image(tile) -> bool:
    """对内存中的 PIL 瓦片图执行与 is_blank_or_solid_frame 一致的纯色/黑屏判定。"""
    try:
        from PIL import ImageStat

        stat = ImageStat.Stat(tile.convert("L"))
        mean_val = float(stat.mean[0])
        std_val = float(stat.stddev[0])
        return mean_val < 10.0 or mean_val > 245.0 or std_val < 8.0
    except Exception:
        return False


def _find_last_non_blank_local_tile(
    sprite,
    x_len: int,
    y_len: int,
    x_size: int,
    y_size: int,
) -> int:
    """从雪碧图最后一个合法瓦片逆向扫描，返回最后一个非空白瓦片的 0-based 序号（全空返回 -1）。"""
    per_sheet = x_len * y_len
    for local_idx in range(per_sheet - 1, -1, -1):
        row = local_idx // x_len
        col = local_idx % x_len
        x0 = col * x_size
        y0 = row * y_size
        x1 = x0 + x_size
        y1 = y0 + y_size
        if x0 >= sprite.width or y0 >= sprite.height or x1 > sprite.width or y1 > sprite.height:
            continue
        tile = sprite.crop((x0, y0, x1, y1))
        if not _is_blank_tile_image(tile):
            return local_idx
    return -1


def _select_videoshot_indices(
    timestamps: Sequence[float],
    duration: float,
    target_count: int,
    anchor_times: Sequence[float] | None = None,
) -> list[int]:
    """从雪碧图时间索引中选出最多 target_count 个瓦片序号（按时间升序）。

    优先命中 anchor_times，剩余槽位尽量避开首尾 3% 做均匀覆盖。
    """
    total = len(timestamps)
    if total == 0:
        return []
    target_count = max(1, int(target_count))
    if total <= target_count:
        return sorted(range(total), key=lambda i: (timestamps[i], i))

    eff_duration = max(float(duration or 0.0), float(timestamps[-1]), 1.0)
    start_safe = eff_duration * 0.03
    end_safe = eff_duration * 0.97

    chosen: list[int] = []
    chosen_set: set[int] = set()

    # 1. 优先命中锚点时间（保留调用方优先级）
    if anchor_times:
        for anchor in anchor_times:
            if len(chosen) >= target_count:
                break
            if anchor is None:
                continue
            af = float(anchor)
            best_idx = min(range(total), key=lambda i: abs(timestamps[i] - af))
            if best_idx not in chosen_set:
                chosen.append(best_idx)
                chosen_set.add(best_idx)

    # 2. 剩余配额在安全区间内均匀覆盖
    remaining = target_count - len(chosen)
    if remaining > 0:
        safe_pool = [i for i, t in enumerate(timestamps) if start_safe <= t <= end_safe]
        span = max(1e-6, end_safe - start_safe)
        step = span / target_count

        covered_bins: set[int] = set()
        for idx in chosen:
            t = timestamps[idx]
            if start_safe <= t <= end_safe:
                b = min(target_count - 1, max(0, int((t - start_safe) / step)))
                covered_bins.add(b)

        uncovered_bins = [b for b in range(target_count) if b not in covered_bins]
        if len(uncovered_bins) > remaining:
            if remaining == 1:
                pick_bins = [uncovered_bins[len(uncovered_bins) // 2]]
            else:
                pick_bins = [
                    uncovered_bins[round(j * (len(uncovered_bins) - 1) / (remaining - 1))]
                    for j in range(remaining)
                ]
        else:
            pick_bins = uncovered_bins

        for b in pick_bins:
            if len(chosen) >= target_count:
                break
            lo = start_safe + b * step
            hi = lo + step
            center = (lo + hi) / 2.0
            pool = [i for i in safe_pool if i not in chosen_set]
            if not pool:
                pool = [i for i in range(total) if i not in chosen_set]
            if not pool:
                break
            in_bin = [i for i in pool if lo <= timestamps[i] < hi]
            cand = in_bin if in_bin else pool
            best_idx = min(cand, key=lambda i: abs(timestamps[i] - center))
            chosen.append(best_idx)
            chosen_set.add(best_idx)

        while len(chosen) < target_count:
            pool = [i for i in safe_pool if i not in chosen_set]
            if not pool:
                pool = [i for i in range(total) if i not in chosen_set]
            if not pool:
                break
            if chosen:
                best_idx = max(
                    pool,
                    key=lambda i: min(abs(timestamps[i] - timestamps[c]) for c in chosen),
                )
            else:
                best_idx = pool[len(pool) // 2]
            chosen.append(best_idx)
            chosen_set.add(best_idx)

    chosen.sort(key=lambda i: (timestamps[i], i))
    return chosen


def sample_videoshot(
    videoshot_info,
    duration: float,
    out_dir: Path,
    fetch_bytes,
    target_count: int = 6,
    anchor_times: Sequence[float] | None = None,
) -> SamplingResult:
    """从 B 站原生 videoshot 雪碧图按需下载并裁切缩略图。

    时间戳解析顺序：
    1. videoshot_info.index（规范化重复前导 [0, 0, ...]）；
    2. videoshot_info.pvdata_url（fetch_bytes + parse_pvdata_timestamps）；
    3. 无索引兜底：下载尾张雪碧图逆向扫描定位真实有效瓦片数 real_tile_count，
       防止 10x10 尾部黑块填充格占满槽位或拉偏时间戳。
    """
    eff_duration = max(0.0, float(duration or 0.0))
    if videoshot_info is None:
        return SamplingResult(duration=eff_duration, error="无 videoshot 数据", source="videoshot")

    raw_images = _vs_attr(videoshot_info, "images", None)
    if not raw_images and isinstance(videoshot_info, dict):
        raw_images = videoshot_info.get("image")
    images = [_normalize_videoshot_url(u) for u in (raw_images or []) if str(u or "").strip()]
    if not images:
        return SamplingResult(duration=eff_duration, error="videoshot 缺少雪碧图地址", source="videoshot")

    x_len = max(1, int(_vs_attr(videoshot_info, "img_x_len", 10) or 10))
    y_len = max(1, int(_vs_attr(videoshot_info, "img_y_len", 10) or 10))
    x_size = max(1, int(_vs_attr(videoshot_info, "img_x_size", 160) or 160))
    y_size = max(1, int(_vs_attr(videoshot_info, "img_y_size", 90) or 90))
    per_sheet = x_len * y_len
    max_tiles = len(images) * per_sheet

    try:
        from PIL import Image
    except Exception as exc:  # pragma: no cover
        return SamplingResult(duration=eff_duration, error=f"缺少 PIL: {exc}", source="videoshot")

    sheet_images: dict[int, object] = {}

    def _get_sheet(sheet_idx: int):
        if sheet_idx in sheet_images:
            return sheet_images[sheet_idx]
        url = images[sheet_idx]
        if not _is_allowed_url(url):
            logger.warning(f"跳过非 http(s) 的 videoshot 地址: {url}")
            return None
        try:
            raw = fetch_bytes(url)
            if not raw:
                return None
            with Image.open(io.BytesIO(raw)) as loaded:
                rgb = loaded.convert("RGB")
                sheet_images[sheet_idx] = rgb
                return rgb
        except Exception as exc:
            logger.warning(f"下载或解码 videoshot 雪碧图失败 ({url}): {exc}")
            return None

    try:
        # 1. 优先使用 index（规范化前导重复 0）
        timestamps: list[float] = []
        raw_index = _vs_attr(videoshot_info, "index", None) or []
        if raw_index:
            normalized = _dedupe_leading_zeros(raw_index)
            timestamps = [float(t) for t in normalized[:max_tiles]]

        # 2. 次选 pvdata_url 二进制时间索引
        if not timestamps:
            pv_raw_url = _vs_attr(videoshot_info, "pvdata_url", "")
            if not pv_raw_url and isinstance(videoshot_info, dict):
                pv_raw_url = videoshot_info.get("pvdata", "")
            pv_url = _normalize_videoshot_url(pv_raw_url)
            if pv_url and _is_allowed_url(pv_url):
                try:
                    raw_pv = fetch_bytes(pv_url)
                    parsed_pv = parse_pvdata_timestamps(raw_pv) if raw_pv else []
                    if parsed_pv:
                        timestamps = [float(t) for t in parsed_pv[:max_tiles]]
                except Exception as exc:
                    logger.warning(f"拉取或解析 videoshot pvdata 失败 ({pv_url}): {exc}")

        # 3. 尾部黑块扫描兜底：逆向定位最后一个非空白瓦片 real_tile_count
        if not timestamps:
            if eff_duration <= 0:
                return SamplingResult(duration=eff_duration, error="videoshot 缺少时间索引", source="videoshot")
            real_tile_count = 0
            any_sheet_loaded = False
            for sheet_idx in range(len(images) - 1, -1, -1):
                sprite = _get_sheet(sheet_idx)
                if sprite is None:
                    continue
                any_sheet_loaded = True
                last_local = _find_last_non_blank_local_tile(sprite, x_len, y_len, x_size, y_size)
                if last_local >= 0:
                    real_tile_count = sheet_idx * per_sheet + last_local + 1
                    break
            if not any_sheet_loaded:
                return SamplingResult(duration=eff_duration, error="videoshot 雪碧图下载或解码失败", source="videoshot")
            if real_tile_count <= 0:
                return SamplingResult(duration=eff_duration, error="videoshot 瓦片全为空白", source="videoshot")
            timestamps = [round(k * eff_duration / real_tile_count, 2) for k in range(real_tile_count)]

        if not timestamps:
            return SamplingResult(duration=eff_duration, error="videoshot 时间索引为空", source="videoshot")

        selected_indices = _select_videoshot_indices(
            timestamps,
            eff_duration,
            target_count=target_count,
            anchor_times=anchor_times,
        )
        if not selected_indices:
            return SamplingResult(duration=eff_duration, error="未选出有效雪碧图瓦片", source="videoshot")

        # 按需加载选中瓦片所在的雪碧图（已缓存的尾张不会重复下载）
        needed_sheets = sorted({idx // per_sheet for idx in selected_indices})
        for sheet_idx in needed_sheets:
            _get_sheet(sheet_idx)

        if not sheet_images:
            return SamplingResult(duration=eff_duration, error="videoshot 雪碧图下载或解码失败", source="videoshot")

        vs_dir = Path(out_dir) / "videoshot"
        vs_dir.mkdir(parents=True, exist_ok=True)
        for old in vs_dir.glob("*.jpg"):
            old.unlink(missing_ok=True)

        thumbs: list[Sample] = []
        next_index = 1
        for tile_idx in selected_indices:
            sheet_idx = tile_idx // per_sheet
            sprite = sheet_images.get(sheet_idx)
            if sprite is None:
                continue
            local = tile_idx % per_sheet
            row = local // x_len
            col = local % x_len
            x0 = col * x_size
            y0 = row * y_size
            x1 = x0 + x_size
            y1 = y0 + y_size
            if x0 >= sprite.width or y0 >= sprite.height or x1 > sprite.width or y1 > sprite.height:
                continue

            out_path = vs_dir / f"{next_index:05d}.jpg"
            try:
                tile = sprite.crop((x0, y0, x1, y1))
                tile.save(out_path, quality=88)
            except Exception as exc:
                logger.warning(f"裁切 videoshot 瓦片失败 (tile={tile_idx}): {exc}")
                out_path.unlink(missing_ok=True)
                continue

            if is_blank_or_solid_frame(out_path):
                out_path.unlink(missing_ok=True)
                continue

            thumbs.append(Sample(index=next_index, time=round(timestamps[tile_idx], 2), thumb=out_path))
            next_index += 1
    finally:
        for sprite in sheet_images.values():
            try:
                sprite.close()
            except Exception:
                pass

    if not thumbs:
        return SamplingResult(duration=eff_duration, error="videoshot 瓦片全为空白或裁切失败", source="videoshot")

    actual_duration = max(eff_duration, float(timestamps[-1]), 1.0)
    try:
        meta_file = Path(out_dir) / "videoshot" / "videoshot_meta.json"
        meta_file.write_text(
            json.dumps(
                {
                    "source": "videoshot",
                    "duration": eff_duration or actual_duration,
                    "frames": [
                        {"file": s.thumb.name, "time": s.time}
                        for s in thumbs
                        if s.thumb is not None
                    ],
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
    except Exception:
        pass

    return SamplingResult(
        thumbs=thumbs,
        huds=[],
        thumb_fps=round(len(thumbs) / actual_duration, 4),
        hud_interval=0.0,
        duration=eff_duration or actual_duration,
        source="videoshot",
    )


__all__ = [
    "parse_pvdata_timestamps",
    "sample_videoshot",
]
