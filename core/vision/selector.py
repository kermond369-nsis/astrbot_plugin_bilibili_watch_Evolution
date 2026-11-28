"""视觉帧选点、空白/加载屏检测与变化分析（无 ffmpeg / 无网络）。

提供：
1. 感知哈希（dHash）与汉明距离去重；
2. 纯黑/纯白/纯色及极简加载屏检测；
3. 连续缩略图帧间变化分与亮度曲线分析；
4. 等宽时间箱 + 空白重罚 + 锚点加权的场景关键帧选点；
5. 按时长与文本密度规划截帧预算与 HUD 时间带间隔。
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from pathlib import Path
from typing import Sequence

# 时长 -> 基础帧数（无文本、普通运动）
BASE_CURVE: tuple[tuple[float, int], ...] = (
    (15, 6),
    (30, 8),
    (60, 12),
    (120, 16),
    (300, 20),
    (600, 24),
    (900, 28),
    (1800, 36),
    (3600, 44),
)

# 游戏实况最低帧数下限，保证操作栏与阶段变化被充分覆盖
GAMEPLAY_FLOOR = 18


def _open_gray_image(image_or_path):
    """接受 Path / str 或 PIL.Image，返回 (gray_image, need_close)。"""
    from PIL import Image

    if isinstance(image_or_path, (str, Path)):
        img = Image.open(image_or_path)
        try:
            gray = img.convert("L")
        finally:
            img.close()
        return gray
    return image_or_path.convert("L")


def compute_dhash(image_path: Path | str, hash_size: int = 8) -> int | None:
    """计算图片的差分感知哈希（dHash，默认 64-bit）。"""
    try:
        from PIL import Image

        resampling = getattr(Image, "Resampling", Image).BILINEAR
        gray = _open_gray_image(image_path)
        resized = gray.resize((hash_size + 1, hash_size), resampling)
        pixels = list(resized.getdata())

        diff = 0
        for row in range(hash_size):
            row_start = row * (hash_size + 1)
            for col in range(hash_size):
                left = pixels[row_start + col]
                right = pixels[row_start + col + 1]
                diff = (diff << 1) | (1 if left > right else 0)
        return diff
    except Exception:
        return None


def hamming_distance(hash1: int, hash2: int) -> int:
    """计算两个整数感知哈希之间的汉明距离。"""
    return bin(int(hash1) ^ int(hash2)).count("1")


def is_blank_or_solid_frame(image_path: Path | str, threshold_std: float = 8.0) -> bool:
    """检测是否为纯黑屏、纯白屏或无细节纯色帧。"""
    try:
        from PIL import ImageStat

        gray = _open_gray_image(image_path)
        stat = ImageStat.Stat(gray)
        mean_val = float(stat.mean[0])
        std_val = float(stat.stddev[0])
        if mean_val < 10.0 or mean_val > 245.0 or std_val < float(threshold_std):
            return True
        return False
    except Exception:
        return False


def is_loading_or_uniform_frame(
    image_path: Path | str,
    *,
    dark_mean: float = 16.0,
    bright_mean: float = 242.0,
    std_threshold: float = 11.0,
    edge_threshold: float = 2.0,
) -> bool:
    """检测黑屏、白屏、纯色帧或极简加载/过渡界面（如黑底小字 Loading / 纯色过渡屏）。"""
    try:
        from PIL import Image, ImageStat

        resampling = getattr(Image, "Resampling", Image).BILINEAR
        gray = _open_gray_image(image_path)
        stat = ImageStat.Stat(gray)
        mean_val = float(stat.mean[0])
        std_val = float(stat.stddev[0])

        # 1. 基础纯黑/纯白/极低对比度
        if mean_val < 10.0 or mean_val > 245.0 or std_val < float(std_threshold):
            return True

        # 2. 在 64x36 缩略灰度图上评估均匀像素占比与平均梯度
        small = gray.resize((64, 36), resampling)
        pixels = list(small.getdata())
        total = len(pixels)
        if total == 0:
            return True

        # 水平 + 垂直梯度均值
        grad_sum = 0.0
        grad_cnt = 0
        for r in range(36):
            base = r * 64
            for c in range(63):
                grad_sum += abs(pixels[base + c + 1] - pixels[base + c])
                grad_cnt += 1
        for r in range(35):
            base = r * 64
            nxt = (r + 1) * 64
            for c in range(64):
                grad_sum += abs(pixels[nxt + c] - pixels[base + c])
                grad_cnt += 1
        edge_mean = grad_sum / max(1, grad_cnt)

        # 极暗/极亮加载屏（如黑底带少量白色文字/旋转图标）
        dark_ratio = sum(1 for p in pixels if p < 20) / total
        bright_ratio = sum(1 for p in pixels if p > 236) / total
        if mean_val < float(dark_mean) and (dark_ratio >= 0.85 or edge_mean < float(edge_threshold) * 1.4):
            return True
        if mean_val > float(bright_mean) and (bright_ratio >= 0.85 or edge_mean < float(edge_threshold) * 1.4):
            return True

        # 纯色底 + 极小角落提示/加载条：超过 92% 像素贴近中位值且边缘极稀
        sorted_px = sorted(pixels)
        median_px = sorted_px[total // 2]
        uniform_ratio = sum(1 for p in pixels if abs(p - median_px) <= 10) / total
        if uniform_ratio >= 0.92 and edge_mean < float(edge_threshold):
            return True
        return False
    except Exception:
        return False


def filter_and_deduplicate_frames(
    frame_tuples: Sequence[tuple[Path, float]],
    max_hamming_threshold: int = 6,
    max_keep: int = 8,
) -> list[tuple[Path, float]]:
    """对候选截图执行空白过滤与感知哈希去重。"""
    selected: list[tuple[Path, float]] = []
    selected_hashes: list[int] = []

    for path, timestamp in frame_tuples:
        if not Path(path).exists():
            continue
        if is_blank_or_solid_frame(path):
            continue
        img_hash = compute_dhash(path)
        if img_hash is None:
            continue
        if any(hamming_distance(img_hash, prev) <= max_hamming_threshold for prev in selected_hashes):
            continue
        selected.append((path, timestamp))
        selected_hashes.append(img_hash)
        if len(selected) >= max_keep:
            break
    return selected


def analyze_changes(thumbs: Sequence[Path]) -> tuple[list[float], list[float]]:
    """返回 (变化分, 亮度) 两个与 thumbs 等长的列表。

    变化分采用 64x36 灰度图的帧间平均绝对差，兼顾稳定性与极低 CPU 开销。
    """
    try:
        from PIL import Image
    except Exception:  # pragma: no cover
        return [0.0] * len(thumbs), [0.0] * len(thumbs)

    diffs: list[float] = []
    brightness: list[float] = []
    prev_data: list[int] | None = None

    for path in thumbs:
        try:
            with Image.open(path) as img:
                gray = img.convert("L").resize((64, 36))
                curr_data = list(gray.getdata())
            if prev_data is None:
                diffs.append(0.0)
            else:
                diff = sum(abs(a - b) for a, b in zip(curr_data, prev_data)) / (64 * 36)
                diffs.append(round(float(diff), 2))
            brightness.append(round(sum(curr_data) / (64 * 36), 1))
            prev_data = curr_data
        except Exception:
            diffs.append(0.0)
            brightness.append(0.0)
    return diffs, brightness


def _interp(points: Sequence[tuple[float, float]], value: float) -> float:
    value = max(0.0, float(value or 0))
    if value <= points[0][0]:
        return float(points[0][1])
    for (left_x, left_y), (right_x, right_y) in zip(points, points[1:]):
        if value <= right_x:
            ratio = (value - left_x) / max(1e-9, right_x - left_x)
            return left_y + (right_y - left_y) * ratio
    return float(points[-1][1])


def plan_frame_count(
    duration: float,
    text_chars: int = 0,
    has_outline: bool = False,
    gameplay: bool = False,
) -> int:
    """按片长、文本量与内容特征返回建议截帧数（6~48）。"""
    base = _interp(BASE_CURVE, duration)
    if text_chars >= 1200:
        base *= 0.72
    elif text_chars >= 400:
        base *= 0.86
    elif text_chars > 0:
        base *= 0.95
    else:
        base *= 1.15
    if has_outline:
        base *= 0.85
    if gameplay:
        base = max(base, GAMEPLAY_FLOOR)
    return int(max(6, min(48, round(base))))


@dataclass
class SceneSelection:
    """选点结果：时间点列表与每个点被选中的理由。"""

    times: list[float] = field(default_factory=list)
    reasons: list[str] = field(default_factory=list)

    def add(self, time_point: float, reason: str) -> None:
        self.times.append(float(time_point))
        self.reasons.append(reason)


def select_scene_times(
    sample_times: Sequence[float],
    change_scores: Sequence[float],
    target: int,
    duration: float,
    min_gap_ratio: float = 0.45,
    *,
    brightness: Sequence[float] | None = None,
    anchor_times: Sequence[float] | None = None,
) -> SceneSelection:
    """从等间隔样本中选出最多 target 个时间点（等宽时间箱 + 空白惩罚 + 锚点加权 + 去重）。"""
    times = [float(t) for t in sample_times]
    if not times:
        return SceneSelection()

    duration = max(1.0, float(duration or times[-1] + 1))
    target = max(1, int(target))
    start_safe = duration * 0.03
    end_safe = duration * 0.97

    scores = [float(s or 0.0) for s in change_scores]
    if len(scores) < len(times):
        scores = scores + [0.0] * (len(times) - len(scores))

    blank_flags = [False] * len(times)
    if brightness is not None:
        for i, b in enumerate(brightness):
            if i >= len(times):
                break
            if b is not None:
                bv = float(b)
                if bv < 18.0 or bv > 245.0:
                    blank_flags[i] = True

    anchors: list[float] = []
    if anchor_times is not None:
        for a in anchor_times:
            if a is not None:
                af = float(a)
                if math.isfinite(af):
                    anchors.append(af)

    span = max(1e-6, end_safe - start_safe)
    step = span / target
    ratio = max(0.1, float(min_gap_ratio or 0.45))
    radius = max(3.0, step * ratio)
    selection = SceneSelection()

    def _anchor_boost(t: float) -> float:
        if not anchors:
            return 0.0
        dist = min(abs(t - a) for a in anchors)
        if dist < radius:
            return 25.0 * (1.0 - dist / radius)
        return 0.0

    for k in range(target):
        lo = start_safe + k * step
        hi = lo + step
        center = (lo + hi) / 2.0
        candidates = [i for i, t in enumerate(times) if lo <= t < hi]
        if not candidates:
            candidates = [min(range(len(times)), key=lambda i: abs(times[i] - center))]

        # 优先在非空白候选中挑选，避免黑屏/白屏转场凭高像素差胜出
        non_blank = [i for i in candidates if not blank_flags[i]]
        pool = non_blank if non_blank else candidates

        def _base_score(i: int) -> float:
            penalty = 60.0 if blank_flags[i] else 0.0
            return scores[i] - penalty - abs(times[i] - center) / max(1e-6, step) * 4.0

        def _total_score(i: int) -> float:
            return _base_score(i) + _anchor_boost(times[i])

        baseline_best = max(pool, key=_base_score)
        best = max(pool, key=_total_score)
        ts = round(times[best], 1)

        # 去重：若该时间点已被相邻箱选中，顺延至箱内最近的未用样本
        if ts in selection.times:
            remaining = [i for i in pool if round(times[i], 1) not in selection.times]
            if not remaining and pool is not candidates:
                remaining = [i for i in candidates if round(times[i], 1) not in selection.times]
            if remaining:
                baseline_best = max(remaining, key=_base_score)
                best = max(remaining, key=_total_score)
                ts = round(times[best], 1)
        if ts in selection.times:
            continue

        boost = _anchor_boost(times[best])
        if boost > 0.0 and (best != baseline_best or boost >= scores[best]):
            reason = "锚点命中"
        elif scores[best] > 0:
            reason = "画面变化"
        else:
            reason = "等宽覆盖"
        selection.add(ts, reason)

    order = sorted(range(len(selection.times)), key=lambda i: selection.times[i])
    return SceneSelection(
        times=[selection.times[i] for i in order],
        reasons=[selection.reasons[i] for i in order],
    )


def plan_sheet_grid(count: int, cols: int = 3, rows: int = 2) -> list[list[int]]:
    """把 N 帧按 cols*rows 一组切分，返回每张联表包含的帧序号（0-based）。"""
    per_sheet = max(1, int(cols) * int(rows))
    return [list(range(i, min(i + per_sheet, count))) for i in range(0, count, per_sheet)]


def hud_interval(duration: float, max_sheets: int = 6, cells_per_sheet: int = 32) -> float:
    """计算在 max_sheets 张图内覆盖全片所需的最小 HUD 采样间隔（秒）。"""
    duration = max(1.0, float(duration or 0))
    capacity = max(1, int(max_sheets) * int(cells_per_sheet))
    return max(1.0, round(duration / capacity, 2))


def hud_sheet_count(duration: float, interval: float, cells_per_sheet: int = 32) -> int:
    """按时长与间隔估算需要生成的 HUD 拼板张数。"""
    if duration <= 0 or interval <= 0:
        return 1
    return max(1, math.ceil(duration / (interval * max(1, cells_per_sheet))))


__all__ = [
    "BASE_CURVE",
    "GAMEPLAY_FLOOR",
    "SceneSelection",
    "compute_dhash",
    "hamming_distance",
    "is_blank_or_solid_frame",
    "is_loading_or_uniform_frame",
    "filter_and_deduplicate_frames",
    "analyze_changes",
    "plan_frame_count",
    "select_scene_times",
    "plan_sheet_grid",
    "hud_interval",
    "hud_sheet_count",
]
