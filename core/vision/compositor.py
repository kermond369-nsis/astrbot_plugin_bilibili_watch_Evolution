"""视觉证据拼板合成器（场景联表 / 底栏 HUD / 上下双区游戏 HUD / 评论附图高清单板）。"""

from __future__ import annotations

import math
from pathlib import Path
from typing import Sequence

from core.models import Sample
from core.utils.timecode import format_time_point
from core.vision.gameplay_hud import (
    _crop_window,
    choose_hud_window_for_images,
    estimate_content_box,
)

# 常见中文字体探测路径（Windows / Linux），用于评论附图中文标签清晰渲染
_CJK_FONT_CANDIDATES: tuple[str, ...] = (
    "C:/Windows/Fonts/msyh.ttc",
    "C:/Windows/Fonts/msyhbd.ttc",
    "C:/Windows/Fonts/simhei.ttf",
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/noto-cjk/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc",
    "/usr/share/fonts/truetype/wqy/wqy-microhei.ttc",
    "/usr/share/fonts/truetype/droid/DroidSansFallbackFull.ttf",
)


def _load_font(size: int, *, prefer_cjk: bool = False):
    try:
        from PIL import ImageFont

        if prefer_cjk:
            for candidate in _CJK_FONT_CANDIDATES:
                if Path(candidate).exists():
                    try:
                        return ImageFont.truetype(candidate, size=size)
                    except Exception:
                        continue
        try:
            return ImageFont.load_default(size=size)
        except TypeError:  # Pillow < 10
            return ImageFont.load_default()
    except Exception:  # pragma: no cover
        return None


def _crop_box(image, box: tuple[float, float, float, float]):
    width, height = image.size
    left = int(width * box[0])
    top = int(height * box[1])
    right = int(width * box[2])
    bottom = int(height * box[3])
    if right - left < 8 or bottom - top < 8:
        return image
    return image.crop((left, top, right, bottom))


def _fit(image, box: tuple[int, int]):
    from PIL import Image, ImageOps

    method = getattr(Image, "Resampling", Image).LANCZOS
    return ImageOps.contain(image, box, method=method)


def compose_contact_sheet(
    samples: Sequence[Sample],
    out_path: Path,
    cols: int = 3,
    rows: int = 2,
    cell: tuple[int, int] = (640, 360),
) -> Path | None:
    """把缩略图拼成 16:9 场景联表，每格顶部标注序号与时间戳。"""
    try:
        from PIL import Image, ImageDraw
    except Exception:  # pragma: no cover
        return None

    items = [s for s in samples if s.thumb and Path(s.thumb).exists()]
    if not items:
        return None

    cell_w, cell_h = int(cell[0]), int(cell[1])
    label_h = 22
    canvas = Image.new("RGB", (cols * cell_w, rows * (cell_h + label_h)), (12, 12, 12))
    draw = ImageDraw.Draw(canvas)
    font = _load_font(16)

    for slot, sample in enumerate(items[: cols * rows]):
        col, row = slot % cols, slot // cols
        x0, y0 = col * cell_w, row * (cell_h + label_h)
        draw.rectangle([x0, y0, x0 + cell_w, y0 + label_h], fill=(0, 0, 0))
        draw.text(
            (x0 + 6, y0 + 3),
            f"{slot + 1:02d}  {format_time_point(sample.time)}",
            fill=(255, 214, 64),
            font=font,
        )
        try:
            with Image.open(sample.thumb) as img:
                fitted = _fit(img.convert("RGB"), (cell_w - 4, cell_h - 4))
                canvas.paste(
                    fitted,
                    (
                        x0 + (cell_w - fitted.width) // 2,
                        y0 + label_h + (cell_h - fitted.height) // 2,
                    ),
                )
        except Exception:
            continue

    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    canvas.save(out_path, quality=88)
    return out_path


def compose_hud_sheet(
    samples: Sequence[Sample],
    out_path: Path,
    cols: int = 4,
    rows: int = 8,
    cell_width: int = 400,
    portrait: bool = False,
) -> Path | None:
    """把底栏 HUD 裁片按时间顺序拼成单区「操作栏时间带」。"""
    try:
        from PIL import Image, ImageDraw
    except Exception:  # pragma: no cover
        return None

    items = [s for s in samples if s.hud and Path(s.hud).exists()][: cols * rows]
    if not items:
        return None

    box = estimate_content_box([Path(s.hud) for s in items if s.hud])
    loaded: list[tuple[Sample, object]] = []
    for sample in items:
        try:
            with Image.open(sample.hud) as img:
                image = img.convert("RGB")
                if box:
                    image = _crop_box(image, box)
                loaded.append((sample, image))
        except Exception:
            continue
    if not loaded:
        return None

    if not portrait:
        window = choose_hud_window_for_images([image for _, image in loaded])
        loaded = [(sample, _crop_window(image, window)) for sample, image in loaded]

    ratios = [image.width / max(1, image.height) for _, image in loaded]
    ratios.sort()
    aspect = ratios[len(ratios) // 2] if ratios else 4.6
    cell_h = int(max(46, min(140, cell_width / max(1.0, aspect))))
    label_h = 16
    canvas = Image.new("RGB", (cols * cell_width, rows * (cell_h + label_h)), (8, 8, 8))
    draw = ImageDraw.Draw(canvas)
    font = _load_font(13)

    for slot, (sample, image) in enumerate(loaded):
        col, row = slot % cols, slot // cols
        x0, y0 = col * cell_width, row * (cell_h + label_h)
        draw.rectangle([x0, y0, x0 + cell_width, y0 + label_h], fill=(0, 0, 0))
        draw.text((x0 + 4, y0 + 1), format_time_point(sample.time), fill=(255, 214, 64), font=font)
        fitted = _fit(image, (cell_width - 2, cell_h - 2))
        canvas.paste(
            fitted,
            (
                x0 + (cell_width - fitted.width) // 2,
                y0 + label_h + (cell_h - fitted.height) // 2,
            ),
        )

    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    canvas.save(out_path, quality=90)
    return out_path


def compose_gameplay_dual_hud_sheet(
    samples: Sequence[Sample],
    out_path: Path,
    cols: int = 3,
    rows: int = 6,
    cell_width: int = 520,
    portrait: bool = False,
) -> Path | None:
    """把游戏实况的顶栏 + 底栏双区 HUD 拼成高可读操作时间带（默认 3x6=18 格，1560px 宽）。

    每格垂直排布：
    1. 时间戳标题栏（如 `01  00:16`）；
    2. 顶栏全宽带（sample.hud_top：左上角技能名横幅 / 中央 BOSS 血条 / 右上角倒计时）；
    3. 2px 清晰分隔线；
    4. 底栏带（sample.hud：自动择优横向窗口的 24% 完整技能卡与费用条）。
    若样本缺少 hud_top，自动优雅降级为底栏单区排布。
    """
    try:
        from PIL import Image, ImageDraw
    except Exception:  # pragma: no cover
        return None

    items = [
        s
        for s in samples
        if (s.hud and Path(s.hud).exists()) or (s.hud_top and Path(s.hud_top).exists())
    ][: cols * rows]
    if not items:
        return None

    bot_paths = [Path(s.hud) for s in items if s.hud and Path(s.hud).exists()]
    bot_box = estimate_content_box(bot_paths) if bot_paths else None

    loaded: list[tuple[Sample, object | None, object | None]] = []
    for sample in items:
        top_img = None
        bot_img = None
        if sample.hud_top and Path(sample.hud_top).exists():
            try:
                with Image.open(sample.hud_top) as img:
                    top_img = img.convert("RGB")
            except Exception:
                top_img = None
        if sample.hud and Path(sample.hud).exists():
            try:
                with Image.open(sample.hud) as img:
                    bot_img = img.convert("RGB")
                    if bot_box:
                        bot_img = _crop_box(bot_img, bot_box)
            except Exception:
                bot_img = None
        if top_img is not None or bot_img is not None:
            loaded.append((sample, top_img, bot_img))

    if not loaded:
        return None

    bot_images = [bot for _, _, bot in loaded if bot is not None]
    if bot_images and not portrait:
        window = choose_hud_window_for_images(bot_images)
        loaded = [
            (sample, top, _crop_window(bot, window) if bot is not None else None)
            for sample, top, bot in loaded
        ]

    top_images = [top for _, top, _ in loaded if top is not None]
    bot_images = [bot for _, _, bot in loaded if bot is not None]
    has_any_top = bool(top_images)
    has_any_bot = bool(bot_images)

    inner_w = max(64, int(cell_width) - 4)
    label_h = 22
    divider_h = 2 if (has_any_top and has_any_bot) else 0
    cell_pad_y = 4

    if has_any_top:
        top_ratios = sorted(im.width / max(1, im.height) for im in top_images)
        top_aspect = top_ratios[len(top_ratios) // 2]
        top_h = int(max(44, min(110, round(inner_w / max(1.0, top_aspect)))))
    else:
        top_h = 0

    if has_any_bot:
        bot_ratios = sorted(im.width / max(1, im.height) for im in bot_images)
        bot_aspect = bot_ratios[len(bot_ratios) // 2]
        bot_h = int(max(64, min(180, round(inner_w / max(1.0, bot_aspect)))))
    else:
        bot_h = 0

    cell_total_h = label_h + top_h + divider_h + bot_h + cell_pad_y
    used_rows = min(rows, max(1, math.ceil(len(loaded) / max(1, cols))))

    canvas_w = cols * cell_width
    canvas_h = used_rows * cell_total_h
    canvas = Image.new("RGB", (canvas_w, canvas_h), (10, 12, 16))
    draw = ImageDraw.Draw(canvas)
    font = _load_font(15)

    for slot, (sample, top_img, bot_img) in enumerate(loaded):
        col, row = slot % cols, slot // cols
        x0 = col * cell_width
        y0 = row * cell_total_h

        # 单元格边框与时间戳顶栏
        draw.rectangle(
            [x0, y0, x0 + cell_width - 1, y0 + cell_total_h - 1],
            outline=(42, 48, 60),
            width=1,
        )
        draw.rectangle([x0 + 1, y0 + 1, x0 + cell_width - 2, y0 + label_h], fill=(16, 20, 28))
        draw.text(
            (x0 + 6, y0 + 3),
            f"{slot + 1:02d}  {format_time_point(sample.time)}",
            fill=(255, 214, 64),
            font=font,
        )

        cursor_y = y0 + label_h + 1
        if has_any_top:
            if top_img is not None:
                fitted_top = _fit(top_img, (inner_w, top_h))
                canvas.paste(
                    fitted_top,
                    (
                        x0 + (cell_width - fitted_top.width) // 2,
                        cursor_y + (top_h - fitted_top.height) // 2,
                    ),
                )
            cursor_y += top_h

        if divider_h > 0:
            draw.rectangle(
                [x0 + 2, cursor_y, x0 + cell_width - 3, cursor_y + divider_h - 1],
                fill=(78, 110, 150),
            )
            cursor_y += divider_h

        if has_any_bot and bot_img is not None:
            fitted_bot = _fit(bot_img, (inner_w, bot_h))
            canvas.paste(
                fitted_bot,
                (
                    x0 + (cell_width - fitted_bot.width) // 2,
                    cursor_y + (bot_h - fitted_bot.height) // 2,
                ),
            )

    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    canvas.save(out_path, quality=92)
    return out_path


def compose_comment_image_board(
    image_paths: Sequence[tuple[Path, str]],
    out_path: Path,
    max_per_board: int = 6,
) -> list[Path]:
    """将评论区精选附图（如 UP 主置顶练度/配装/参数表）合成为高清单板。

    - 每板最多 max_per_board 张（默认 6 张）；
    - <=4 张按 1x1 / 2x1 / 2x2 排布，单格 960x540 保持文字与数值纤毫毕现；
    - 5~6 张按 2x3 排布，单格 800x450，5 张置顶图可一板清晰收全；
    - 超出单板上限时自动拆分多张拼板并返回所有生成路径。
    """
    try:
        from PIL import Image, ImageDraw
    except Exception:  # pragma: no cover
        return []

    valid_items: list[tuple[Path, str]] = []
    for raw_path, label in image_paths:
        p = Path(raw_path)
        if p.exists():
            valid_items.append((p, str(label or "").strip()))
    if not valid_items:
        return []

    per_board = max(1, int(max_per_board))
    chunks = [valid_items[i : i + per_board] for i in range(0, len(valid_items), per_board)]

    out_base = Path(out_path)
    out_base.parent.mkdir(parents=True, exist_ok=True)
    suffix = out_base.suffix or ".jpg"
    label_h = 30
    font = _load_font(18, prefer_cjk=True)
    outputs: list[Path] = []
    global_idx = 1

    for board_no, chunk in enumerate(chunks, start=1):
        count = len(chunk)
        if count == 1:
            cols, rows, cell_w, cell_h = 1, 1, 960, 540
        elif count == 2:
            cols, rows, cell_w, cell_h = 2, 1, 960, 540
        elif count <= 4:
            cols, rows, cell_w, cell_h = 2, 2, 960, 540
        elif count <= 6:
            cols, rows, cell_w, cell_h = 2, 3, 800, 450
        else:
            cols = 3
            rows = math.ceil(count / cols)
            cell_w, cell_h = 800, 450

        canvas = Image.new("RGB", (cols * cell_w, rows * (cell_h + label_h)), (14, 16, 20))
        draw = ImageDraw.Draw(canvas)

        pasted_any = False
        for slot, (img_path, label) in enumerate(chunk):
            col, row = slot % cols, slot // cols
            x0 = col * cell_w
            y0 = row * (cell_h + label_h)
            draw.rectangle(
                [x0, y0, x0 + cell_w - 1, y0 + cell_h + label_h - 1],
                outline=(48, 56, 70),
                width=1,
            )
            draw.rectangle([x0 + 1, y0 + 1, x0 + cell_w - 2, y0 + label_h], fill=(22, 28, 38))
            title = f"[{global_idx}] {label}" if label else f"[{global_idx}]"
            draw.text((x0 + 10, y0 + 5), title[:48], fill=(255, 220, 88), font=font)
            global_idx += 1

            try:
                with Image.open(img_path) as img:
                    fitted = _fit(img.convert("RGB"), (cell_w - 8, cell_h - 8))
                    canvas.paste(
                        fitted,
                        (
                            x0 + (cell_w - fitted.width) // 2,
                            y0 + label_h + (cell_h - fitted.height) // 2,
                        ),
                    )
                    pasted_any = True
            except Exception:
                continue

        if not pasted_any:
            continue

        if len(chunks) == 1:
            target_path = out_base
        else:
            target_path = out_base.with_name(f"{out_base.stem}_{board_no}{suffix}")
        canvas.save(target_path, quality=92)
        outputs.append(target_path)

    return outputs


__all__ = [
    "compose_contact_sheet",
    "compose_hud_sheet",
    "compose_gameplay_dual_hud_sheet",
    "compose_comment_image_board",
]
