"""游戏实况双区 HUD 裁切、有效内容框估计与事件驱动帧筛选。

v2.0 核心升级：
1. 底栏扩展至 24%（HUD_BOTTOM_FRACTION），完整保留技能卡费用圆圈与 COST 条；
2. 新增顶栏 17%（HUD_TOP_FRACTION），完整捕捉顶部技能名横幅、BOSS 血条/异常状态与游戏内倒计时；
3. 新增 select_gameplay_event_frames：过滤加载/纯色废帧，融合顶栏+底栏区域变化分，
   以「时间箱相位覆盖 + 高变化 UI 事件峰值」选出真正包含出牌/切卡/技能横幅的关键帧。
"""

from __future__ import annotations

from pathlib import Path
from typing import Sequence

from core.models import Sample
from core.vision.selector import is_blank_or_solid_frame, is_loading_or_uniform_frame

# v2.0 裁切规范（递增版本号以自动失效 v1.x 旧帧缓存）
HUD_BOTTOM_FRACTION: tuple[float, float, float, float] = (0.0, 0.76, 1.0, 0.24)
HUD_TOP_FRACTION: tuple[float, float, float, float] = (0.0, 0.0, 1.0, 0.17)
HUD_PORTRAIT_FRACTION: tuple[float, float, float, float] = (0.0, 0.74, 1.0, 0.26)
HUD_PORTRAIT_TOP_FRACTION: tuple[float, float, float, float] = (0.0, 0.0, 1.0, 0.16)
HUD_FRACTION = HUD_BOTTOM_FRACTION
HUD_CROP_VERSION = 4

# 横屏底栏自适应横向窗口候选（左 / 中 / 右），右侧留足 52% 宽度避免切掉最左技能卡
HUD_WINDOW_CANDIDATES: tuple[tuple[float, float], ...] = (
    (0.0, 0.52),
    (0.15, 0.75),
    (0.48, 1.0),
)


def hud_crop_fraction(portrait: bool = False) -> tuple[float, float, float, float]:
    """返回底栏 HUD 裁切比例 (x, y, w, h)。"""
    return HUD_PORTRAIT_FRACTION if portrait else HUD_BOTTOM_FRACTION


def hud_top_fraction(portrait: bool = False) -> tuple[float, float, float, float]:
    """返回顶栏 HUD 裁切比例 (x, y, w, h)。"""
    return HUD_PORTRAIT_TOP_FRACTION if portrait else HUD_TOP_FRACTION


def estimate_content_box(
    images: Sequence[Path],
    sample_limit: int = 12,
) -> tuple[float, float, float, float] | None:
    """估计一组帧的有效内容区域（剔除上下/左右恒定黑边）。

    返回归一化比例 (left, top, right, bottom)；估计失败或样本不足返回 None。
    """
    try:
        from PIL import Image
    except Exception:  # pragma: no cover
        return None

    paths = [Path(p) for p in images if Path(p).exists()][:sample_limit]
    if len(paths) < 3:
        return None

    dark_hits = [[0] * 64 for _ in range(36)]
    frame_count = 0
    for path in paths:
        try:
            with Image.open(path) as img:
                pixels = list(img.convert("L").resize((64, 36)).getdata())
        except Exception:
            continue
        frame_count += 1
        for row in range(36):
            base = row * 64
            for col in range(64):
                if pixels[base + col] < 12:
                    dark_hits[row][col] += 1

    if frame_count < 3:
        return None

    rows_dark = [
        sum(1 for col in range(64) if dark_hits[row][col] / frame_count >= 0.9) / 64 >= 0.9
        for row in range(36)
    ]
    cols_dark = [
        sum(1 for row in range(36) if dark_hits[row][col] / frame_count >= 0.9) / 36 >= 0.9
        for col in range(64)
    ]

    top = 0
    while top < 36 and rows_dark[top]:
        top += 1
    bottom = 36
    while bottom > top and rows_dark[bottom - 1]:
        bottom -= 1
    left = 0
    while left < 64 and cols_dark[left]:
        left += 1
    right = 64
    while right > left and cols_dark[right - 1]:
        right -= 1

    if right - left < 8 or bottom - top < 8:
        return None
    return (left / 64.0, top / 36.0, right / 64.0, bottom / 36.0)


def _edge_profile(image) -> list[float]:
    """计算底栏图逐列水平边缘强度（96 列，3 列滑动平均）。"""
    gray = image.convert("L").resize((96, 16))
    pixels = list(gray.getdata())
    profile: list[float] = []
    for x in range(95):
        total = 0
        for y in range(16):
            base = y * 96 + x
            total += abs(pixels[base + 1] - pixels[base])
        profile.append(total / 16.0)

    smooth: list[float] = []
    for i in range(len(profile)):
        lo = max(0, i - 1)
        hi = min(len(profile), i + 2)
        smooth.append(sum(profile[lo:hi]) / max(1, hi - lo))
    return smooth


def _best_window(profiles: Sequence[Sequence[float]]) -> tuple[float, float]:
    if not profiles:
        return HUD_WINDOW_CANDIDATES[1]
    count = len(profiles[0])
    avg = [
        sum(profile[i] for profile in profiles) / len(profiles)
        for i in range(count)
    ]
    best = HUD_WINDOW_CANDIDATES[1]
    best_score = -1.0
    for start, end in HUD_WINDOW_CANDIDATES:
        lo = int(start * count)
        hi = max(lo + 1, int(end * count))
        score = sum(avg[lo:hi]) / (hi - lo)
        if score > best_score:
            best_score = score
            best = (start, end)
    # 画面几乎无边缘（纯色/黑屏）时用居中窗口兜底
    if best_score < 0.8:
        return HUD_WINDOW_CANDIDATES[1]
    return best


def choose_hud_window(image) -> tuple[float, float]:
    """根据单张底栏图的边缘密度选择最活跃的横向窗口（左/中/右）。"""
    return _best_window([_edge_profile(image)])


def choose_hud_window_for_images(images: Sequence[object]) -> tuple[float, float]:
    """根据一组底栏图的平均边缘密度选择统一的横向窗口。"""
    return _best_window([_edge_profile(image) for image in images])


def _crop_window(image, window: tuple[float, float]):
    width, height = image.size
    left = int(width * window[0])
    right = int(width * window[1])
    if right - left < 8:
        return image
    return image.crop((left, 0, right, height))


def crop_frame_region(
    frame_path: Path,
    region: str = "bottom",
    portrait: bool | None = None,
) -> Path | None:
    """按区域裁切关键帧并放大，供视觉细看。

    - "none": 不裁切，返回 None；
    - "bottom": 底栏 24%（横屏自适应窗口 / 竖屏 26% 通栏），放大 2 倍；
    - "top": 有效画面顶部 30%，放大 2 倍；
    - "center": 有效画面中心 60%x60%，放大 1.5 倍；
    - "left" / "right": 左右 50% 宽 x 中部 70% 高，放大 1.5 倍。
    """
    reg = (region or "bottom").strip().lower()
    if reg == "none":
        return None
    if reg not in ("bottom", "top", "center", "left", "right"):
        return None

    try:
        from PIL import Image

        resampling = getattr(Image, "Resampling", Image).LANCZOS
        with Image.open(frame_path) as img:
            width, height = img.size
            if width < 1 or height < 1:
                return None
            if portrait is None:
                portrait = height > width

            # 检测上下黑边，确定内容垂直范围
            small = img.convert("L").resize((64, 36))
            pixels = list(small.getdata())
            content_rows = []
            for row in range(36):
                values = pixels[row * 64 : (row + 1) * 64]
                mean = sum(values) / 64.0
                var = sum((v - mean) ** 2 for v in values) / 64.0
                if mean > 12.0 or var ** 0.5 > 6.0:
                    content_rows.append(row)
            top = content_rows[0] if content_rows else 0
            bottom = content_rows[-1] + 1 if content_rows else 36
            content_top = int(height * top / 36)
            content_bottom = max(content_top + 1, int(height * bottom / 36))
            content_height = max(1, content_bottom - content_top)

            if reg == "bottom":
                fx, fy, fw, fh = hud_crop_fraction(portrait)
                box = (
                    int(width * fx),
                    max(content_top, content_top + int(content_height * fy)),
                    int(width * min(1.0, fx + fw)),
                    min(content_bottom, content_top + int(content_height * (fy + fh))),
                )
                band = img.crop(box)
                window = (0.0, 1.0) if portrait else choose_hud_window(band)
                crop = _crop_window(band, window)
                crop = crop.resize((max(1, crop.width * 2), max(1, crop.height * 2)), resampling)
                suffix = "_hud.jpg"
            elif reg == "top":
                box = (
                    0,
                    content_top,
                    width,
                    min(content_bottom, content_top + max(1, int(content_height * 0.30))),
                )
                crop = img.crop(box)
                crop = crop.resize((max(1, crop.width * 2), max(1, crop.height * 2)), resampling)
                suffix = "_top.jpg"
            elif reg == "center":
                left = min(width - 1, int(width * 0.20))
                right = max(left + 1, min(width, int(width * 0.80)))
                top_y = min(content_bottom - 1, content_top + int(content_height * 0.20))
                bottom_y = max(top_y + 1, min(content_bottom, content_top + int(content_height * 0.80)))
                crop = img.crop((left, top_y, right, bottom_y))
                crop = crop.resize(
                    (max(1, int(round(crop.width * 1.5))), max(1, int(round(crop.height * 1.5)))),
                    resampling,
                )
                suffix = "_center.jpg"
            else:
                if reg == "left":
                    left = 0
                    right = max(1, int(width * 0.50))
                else:
                    left = min(width - 1, int(width * 0.50))
                    right = max(left + 1, width)
                top_y = min(content_bottom - 1, content_top + int(content_height * 0.15))
                bottom_y = max(top_y + 1, min(content_bottom, content_top + int(content_height * 0.85)))
                crop = img.crop((left, top_y, right, bottom_y))
                crop = crop.resize(
                    (max(1, int(round(crop.width * 1.5))), max(1, int(round(crop.height * 1.5)))),
                    resampling,
                )
                suffix = f"_{reg}.jpg"

            if crop.width < 1 or crop.height < 1:
                return None
            out = Path(frame_path).with_name(Path(frame_path).stem + suffix)
            crop.convert("RGB").save(out, quality=90)
            return out
    except Exception:
        return None


def crop_hud_frame(frame_path: Path, portrait: bool | None = None) -> Path | None:
    """从整帧裁出底栏 UI 并放大 2 倍（crop_frame_region bottom 别名）。"""
    return crop_frame_region(frame_path, region="bottom", portrait=portrait)


def _sample_is_loading_or_blank(sample: Sample) -> bool:
    """判断游戏 HUD 样本是否属于黑屏/纯色/加载界面。"""
    hud_path = sample.hud if sample.hud and Path(sample.hud).exists() else None
    top_path = sample.hud_top if sample.hud_top and Path(sample.hud_top).exists() else None

    if hud_path is not None and top_path is not None:
        # 底栏纯黑/纯白/纯色，或上下两区同时处于加载/极简纯色状态，均视为非战斗帧
        if is_blank_or_solid_frame(hud_path):
            return True
        if is_loading_or_uniform_frame(hud_path) and is_loading_or_uniform_frame(top_path):
            return True
        return False
    if hud_path is not None:
        return is_blank_or_solid_frame(hud_path) or is_loading_or_uniform_frame(hud_path)
    if top_path is not None:
        return is_blank_or_solid_frame(top_path) or is_loading_or_uniform_frame(top_path)
    if sample.thumb and Path(sample.thumb).exists():
        return is_blank_or_solid_frame(sample.thumb) or is_loading_or_uniform_frame(sample.thumb)
    return True


def _load_rgb_grid(path: Path | None, size: tuple[int, int]) -> list[tuple[int, int, int]] | None:
    if path is None or not Path(path).exists():
        return None
    try:
        from PIL import Image

        resampling = getattr(Image, "Resampling", Image).BILINEAR
        with Image.open(path) as img:
            return list(img.convert("RGB").resize(size, resampling).getdata())
    except Exception:
        return None


def _zoned_rgb_diff(
    curr: list[tuple[int, int, int]] | None,
    prev: list[tuple[int, int, int]] | None,
    width: int,
    height: int,
) -> float:
    """计算 RGB 平均绝对差，并叠加左/中/右三区最大局部变化，放大技能横幅与单张切卡信号。"""
    if curr is None or prev is None or len(curr) != len(prev) or not curr:
        return 0.0

    zone_sums = [0.0, 0.0, 0.0]
    zone_cnts = [0, 0, 0]
    third_a = width // 3
    third_b = (2 * width) // 3

    for r in range(height):
        base = r * width
        for c in range(width):
            idx = base + c
            a = curr[idx]
            b = prev[idx]
            d = (abs(a[0] - b[0]) + abs(a[1] - b[1]) + abs(a[2] - b[2])) / 3.0
            z = 0 if c < third_a else (1 if c < third_b else 2)
            zone_sums[z] += d
            zone_cnts[z] += 1

    total_sum = sum(zone_sums)
    total_cnt = max(1, sum(zone_cnts))
    global_diff = total_sum / total_cnt
    max_zone = max(zone_sums[z] / max(1, zone_cnts[z]) for z in range(3))
    return round(0.6 * global_diff + 0.4 * max_zone, 3)


def select_gameplay_event_frames(
    samples: Sequence[Sample],
    max_frames: int = 108,
    duration: float = 0.0,
) -> list[Sample]:
    """筛选游戏实况双区 HUD 事件帧（过滤加载/黑屏 + 顶底栏联合事件峰值 + 时间箱覆盖）。

    策略：
    1. 丢弃黑屏、纯色、加载界面样本（全被过滤时兜底保留原始存在帧）；
    2. 对相邻保留帧同时计算底栏（技能卡/COST/取消红条）与顶栏（技能名横幅/BOSS血条/倒计时）
       的 RGB 分区变化分并联合加权；
    3. 当有效帧数超过 max_frames 时，用 40% 配额做等宽时间箱覆盖（箱内取最高 UI 事件帧），
       60% 配额按全局最高 UI 事件变化峰值补齐，最后按时间升序返回。
    """
    max_frames = max(1, int(max_frames))
    existing = [
        s
        for s in samples
        if (s.hud and Path(s.hud).exists())
        or (s.hud_top and Path(s.hud_top).exists())
        or (s.thumb and Path(s.thumb).exists())
    ]
    if not existing:
        return []

    existing.sort(key=lambda s: (float(s.time), int(s.index)))

    # 1. 过滤黑屏/纯色/加载界面
    valid = [s for s in existing if not _sample_is_loading_or_blank(s)]
    if not valid:
        valid = existing

    if len(valid) <= max_frames:
        return valid

    # 2. 计算顶栏 + 底栏联合 UI 变化分
    bottom_size = (96, 32)
    top_size = (96, 24)
    scores: list[float] = [0.0] * len(valid)
    prev_bot: list[tuple[int, int, int]] | None = None
    prev_top: list[tuple[int, int, int]] | None = None

    for idx, sample in enumerate(valid):
        bot_path = sample.hud if (sample.hud and Path(sample.hud).exists()) else None
        top_path = sample.hud_top if (sample.hud_top and Path(sample.hud_top).exists()) else None
        if bot_path is None and top_path is None and sample.thumb and Path(sample.thumb).exists():
            bot_path = sample.thumb

        curr_bot = _load_rgb_grid(bot_path, bottom_size)
        curr_top = _load_rgb_grid(top_path, top_size)

        if idx > 0:
            bot_diff = _zoned_rgb_diff(curr_bot, prev_bot, bottom_size[0], bottom_size[1])
            top_diff = _zoned_rgb_diff(curr_top, prev_top, top_size[0], top_size[1])
            has_bot = curr_bot is not None and prev_bot is not None
            has_top = curr_top is not None and prev_top is not None
            if has_bot and has_top:
                combined = 0.55 * bot_diff + 0.45 * top_diff + 0.25 * max(bot_diff, top_diff)
            elif has_bot:
                combined = bot_diff
            elif has_top:
                combined = top_diff
            else:
                combined = 0.0
            scores[idx] = round(combined, 3)

        if curr_bot is not None:
            prev_bot = curr_bot
        if curr_top is not None:
            prev_top = curr_top

    # 3. 混合选点：时间箱覆盖（40%）+ 全局最高 UI 事件峰值（60%）
    t_min = float(valid[0].time)
    t_max = max(float(valid[-1].time), float(duration or 0.0))
    span = max(1e-6, t_max - t_min)

    coverage_quota = max(1, min(max_frames, round(max_frames * 0.40)))
    step = span / coverage_quota
    chosen: set[int] = set()

    for b in range(coverage_quota):
        lo = t_min + b * step
        hi = t_max + 1e-6 if b == coverage_quota - 1 else lo + step
        center = (lo + hi) / 2.0
        in_bin = [i for i, s in enumerate(valid) if lo <= float(s.time) < hi and i not in chosen]
        if not in_bin:
            continue
        best_idx = max(
            in_bin,
            key=lambda i: (scores[i], -abs(float(valid[i].time) - center)),
        )
        chosen.add(best_idx)

    # 剩余配额优先给全局 UI 事件变化峰值
    remaining_indices = [i for i in range(len(valid)) if i not in chosen]
    remaining_indices.sort(key=lambda i: (scores[i], -abs(i - len(valid) // 2)), reverse=True)

    sorted_scores = sorted(scores)
    median_score = sorted_scores[len(sorted_scores) // 2]
    event_floor = max(1.0, median_score * 1.15)

    for idx in remaining_indices:
        if len(chosen) >= max_frames:
            break
        if scores[idx] >= event_floor:
            chosen.add(idx)

    # 若仍有余量（纯静态段较多），按最大时间空隙补齐，维持全片均匀覆盖
    while len(chosen) < max_frames:
        pool = [i for i in range(len(valid)) if i not in chosen]
        if not pool:
            break
        if chosen:
            chosen_times = [float(valid[c].time) for c in chosen]
            best_idx = max(
                pool,
                key=lambda i: (
                    min(abs(float(valid[i].time) - ct) for ct in chosen_times),
                    scores[i],
                ),
            )
        else:
            best_idx = pool[0]
        chosen.add(best_idx)

    ordered = sorted(chosen)
    return [valid[i] for i in ordered]


__all__ = [
    "HUD_BOTTOM_FRACTION",
    "HUD_TOP_FRACTION",
    "HUD_PORTRAIT_FRACTION",
    "HUD_PORTRAIT_TOP_FRACTION",
    "HUD_FRACTION",
    "HUD_CROP_VERSION",
    "HUD_WINDOW_CANDIDATES",
    "hud_crop_fraction",
    "hud_top_fraction",
    "estimate_content_box",
    "choose_hud_window",
    "choose_hud_window_for_images",
    "crop_frame_region",
    "crop_hud_frame",
    "select_gameplay_event_frames",
]
