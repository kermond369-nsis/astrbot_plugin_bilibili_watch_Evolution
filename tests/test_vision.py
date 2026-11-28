"""v2.0 core.vision 视觉采样、雪碧图、双区游戏 HUD、拼板与缓存 离线单测（无网络、无 ffmpeg）。

覆盖：
1. parse_pvdata_timestamps：>H 大端解析、重复前导 [0, 0, ...] 规范化、奇数尾字节与空输入；
2. sample_videoshot：index 规范化、pvdata_url 二进制索引回退、无索引尾部黑块逆向扫描防拉偏、
   按需下载、空白瓦片过滤与 source="videoshot"；
3. selector：compute_dhash / hamming_distance / is_blank_or_solid_frame / is_loading_or_uniform_frame /
   analyze_changes / select_scene_times（空白惩罚 + 锚点加权 + 去重）/ plan_frame_count / hud_interval；
4. gameplay_hud：HUD_CROP_VERSION==4、24% 底栏 + 17% 顶栏比例、crop_frame_region 多区域与竖屏、
   select_gameplay_event_frames（过滤黑屏/加载屏 + 捕捉顶/底栏 UI 事件峰值 + 相位覆盖 + 时间升序）；
5. compositor：compose_contact_sheet、compose_hud_sheet、compose_gameplay_dual_hud_sheet（双区布局、
   尺寸可读性、缺顶栏降级）、compose_comment_image_board（1/4/5/7 张布局与多板拆分）；
6. ffmpeg：build_filter_complex(dual_hud=True/False, portrait=True/False)、MediaExtractor.extract_frame_range、
   sample_stream 缓存命中与三输出 -> 两输出 -> 仅缩略图优雅降级（全离线 mock）；
7. cache：find_cached_frame 同时命中 thumbs 与 videoshot 元数据，cleanup_old_frames 保留 keep_key。
"""

from __future__ import annotations

import io
import json
import os
import struct
import sys
import tempfile
import time
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

STUB_ROOT = PROJECT_ROOT / "tests" / "stub"
if str(STUB_ROOT) not in sys.path:
    sys.path.insert(0, str(STUB_ROOT))

from core.models import Sample, SamplingResult, VideoShot
from core.vision import (
    HUD_BOTTOM_FRACTION,
    HUD_CROP_VERSION,
    HUD_PORTRAIT_FRACTION,
    HUD_TOP_FRACTION,
    MediaExtractor,
    SceneSelection,
    analyze_changes,
    build_filter_complex,
    cleanup_old_frames,
    compose_comment_image_board,
    compose_contact_sheet,
    compose_gameplay_dual_hud_sheet,
    compose_hud_sheet,
    compute_dhash,
    crop_frame_region,
    crop_hud_frame,
    estimate_content_box,
    find_cached_frame,
    hamming_distance,
    hud_crop_fraction,
    hud_interval,
    hud_sheet_count,
    hud_top_fraction,
    is_blank_or_solid_frame,
    is_loading_or_uniform_frame,
    parse_pvdata_timestamps,
    plan_frame_count,
    sample_stream,
    sample_videoshot,
    select_gameplay_event_frames,
    select_scene_times,
)
from core.vision import ffmpeg as ffmpeg_mod


def _make_sprite_bytes(
    cols: int,
    rows: int,
    tile_w: int,
    tile_h: int,
    tile_styles: dict[int, tuple[tuple[int, int, int], tuple[int, int, int]]],
    default_style: tuple[tuple[int, int, int], tuple[int, int, int]] = ((200, 80, 40), (30, 50, 170)),
) -> bytes:
    """使用 PIL 构造合成雪碧图 JPEG bytes。"""
    from PIL import Image

    sheet = Image.new("RGB", (cols * tile_w, rows * tile_h), (0, 0, 0))
    for local_idx in range(cols * rows):
        r = local_idx // cols
        c = local_idx % cols
        x0, y0 = c * tile_w, r * tile_h
        c1, c2 = tile_styles.get(local_idx, default_style)
        half = tile_w // 2
        sheet.paste(c1, (x0, y0, x0 + half, y0 + tile_h))
        sheet.paste(c2, (x0 + half, y0, x0 + tile_w, y0 + tile_h))
    buf = io.BytesIO()
    sheet.save(buf, format="JPEG", quality=92)
    return buf.getvalue()


def _make_hud_bottom_image(
    path: Path,
    *,
    width: int = 960,
    height: int = 230,
    mode: str = "idle",
) -> Path:
    """构造模拟底栏 HUD 图（模拟技能卡区 + COST 条 + 出牌变化/取消红条/加载屏）。"""
    from PIL import Image, ImageDraw

    if mode == "black":
        img = Image.new("RGB", (width, height), (0, 0, 0))
    elif mode == "white":
        img = Image.new("RGB", (width, height), (252, 252, 252))
    elif mode == "loading":
        # 黑底 + 极小角落白字条（加载界面）
        img = Image.new("RGB", (width, height), (6, 8, 12))
        draw = ImageDraw.Draw(img)
        draw.rectangle([width - 90, height - 22, width - 30, height - 12], fill=(220, 220, 220))
    else:
        img = Image.new("RGB", (width, height), (26, 32, 46))
        draw = ImageDraw.Draw(img)
        # 右侧 3 张技能卡底框（位于 52%..96%）
        card_colors = [
            (70, 140, 210),
            (210, 150, 60),
            (90, 190, 120),
        ]
        if mode == "cast_card":
            # 模拟释放技能卡：卡位重排 + 红色「取消」横幅 + 费用条骤降
            card_colors = [
                (235, 50, 50),
                (245, 220, 70),
                (170, 70, 220),
            ]
        for idx, color in enumerate(card_colors):
            cx0 = int(width * (0.54 + idx * 0.13))
            cx1 = cx0 + int(width * 0.11)
            draw.rectangle([cx0, 24, cx1, height - 44], fill=color, outline=(245, 245, 245), width=3)
            # 顶部费用圆圈 (3)(2)(2)
            draw.ellipse([cx0 + 6, 10, cx0 + 40, 44], fill=(20, 120, 230), outline=(255, 255, 255), width=2)
        # 底部 COST 槽
        cost_fill = int(width * (0.70 if mode == "cast_card" else 0.92))
        draw.rectangle([int(width * 0.54), height - 30, cost_fill, height - 10], fill=(40, 220, 245))
        if mode == "cast_card":
            draw.rectangle([int(width * 0.50), 10, int(width * 0.96), 54], fill=(210, 35, 35))

    path.parent.mkdir(parents=True, exist_ok=True)
    img.save(path, quality=90)
    return path


def _make_hud_top_image(
    path: Path,
    *,
    width: int = 960,
    height: int = 164,
    mode: str = "idle",
) -> Path:
    """构造模拟顶栏 HUD 图（左上角技能横幅 + 中央 BOSS 血条 + 右上角倒计时）。"""
    from PIL import Image, ImageDraw

    if mode == "black":
        img = Image.new("RGB", (width, height), (0, 0, 0))
    elif mode == "loading":
        img = Image.new("RGB", (width, height), (8, 8, 10))
        draw = ImageDraw.Draw(img)
        draw.rectangle([20, 20, 60, 28], fill=(180, 180, 180))
    else:
        img = Image.new("RGB", (width, height), (34, 44, 58))
        draw = ImageDraw.Draw(img)
        # 中央 BOSS 血条
        hp_right = int(width * (0.58 if mode == "boss_drop" else 0.68))
        draw.rectangle([int(width * 0.32), 20, int(width * 0.68), 52], fill=(50, 20, 20), outline=(230, 230, 230), width=2)
        draw.rectangle([int(width * 0.32) + 2, 22, hp_right, 50], fill=(220, 50, 70))
        # 右上角倒计时框
        draw.rectangle([int(width * 0.80), 16, int(width * 0.97), 58], fill=(18, 22, 30), outline=(250, 210, 80), width=2)
        # 左上角技能名横幅弹出
        if mode == "skill_banner":
            draw.rectangle([16, 16, int(width * 0.30), 96], fill=(245, 225, 65), outline=(255, 255, 255), width=3)
            draw.rectangle([28, 32, int(width * 0.27), 80], fill=(220, 70, 30))

    path.parent.mkdir(parents=True, exist_ok=True)
    img.save(path, quality=90)
    return path


def test_parse_pvdata_timestamps():
    print(">>> [测试 1] parse_pvdata_timestamps 大端解析与前导 [0, 0] 规范化...")
    # 标准 B 站格式：前导重复 [0, 0, 5, 12, 25, 120, 3600]
    raw_dup = struct.pack(">7H", 0, 0, 5, 12, 25, 120, 3600)
    assert parse_pvdata_timestamps(raw_dup) == [0, 5, 12, 25, 120, 3600]

    # 多个前导 0
    raw_multi = struct.pack(">5H", 0, 0, 0, 10, 20)
    assert parse_pvdata_timestamps(raw_multi) == [0, 10, 20]

    # 无重复前导 0 保持原样
    raw_clean = struct.pack(">4H", 0, 8, 16, 24)
    assert parse_pvdata_timestamps(raw_clean) == [0, 8, 16, 24]

    # 全 0 保留单个 [0]
    assert parse_pvdata_timestamps(struct.pack(">2H", 0, 0)) == [0]

    # 奇数尾字节安全截断 + 空/短输入安全返回
    raw_odd = struct.pack(">3H", 0, 0, 42) + b"\xff"
    assert parse_pvdata_timestamps(raw_odd) == [0, 42]
    assert parse_pvdata_timestamps(b"") == []
    assert parse_pvdata_timestamps(b"\x01") == []
    print("  -> parse_pvdata_timestamps 全部断言通过")


def test_sample_videoshot_pvdata_and_blank_tail():
    print(">>> [测试 2] sample_videoshot：index 规范化、pvdata 回退与尾部黑块逆向扫描...")
    cols, rows, tw, th = 4, 3, 80, 45  # 每张 12 格

    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)

        # 2a. index 带重复前导 [0, 0, ...] 规范化 + 按需下载 + source="videoshot"
        sprite0 = _make_sprite_bytes(cols, rows, tw, th, {1: ((0, 0, 0), (0, 0, 0))})
        sprite1 = _make_sprite_bytes(cols, rows, tw, th, {})
        fetched_a: list[str] = []
        vs_index_dup = VideoShot(
            images=[
                "//i0.hdslb.com/bfs/videoshot/s0.jpg",
                "https://i0.hdslb.com/bfs/videoshot/s1.jpg",
            ],
            index=[0, 0, 10, 20, 30, 40, 50, 60, 70, 80, 90, 100, 110],  # 重复前导 0 -> 实际 12 格 0..110
            img_x_len=cols,
            img_y_len=rows,
            img_x_size=tw,
            img_y_size=th,
        )

        def fetch_a(url: str) -> bytes:
            fetched_a.append(url)
            return sprite0 if url.endswith("s0.jpg") else sprite1

        res_a = sample_videoshot(
            vs_index_dup,
            duration=120.0,
            out_dir=tmp_path / "idx_dup",
            fetch_bytes=fetch_a,
            target_count=4,
            anchor_times=[20.0, 40.0, 60.0, 80.0],
        )
        assert res_a.ok and res_a.source == "videoshot"
        assert [s.time for s in res_a.thumbs] == [20.0, 40.0, 60.0, 80.0], [s.time for s in res_a.thumbs]
        # 全部锚点在 sheet0 (tile 2, 4, 6, 8) -> 不应下载 sheet1
        assert fetched_a == ["https://i0.hdslb.com/bfs/videoshot/s0.jpg"], fetched_a
        assert (tmp_path / "idx_dup" / "videoshot" / "videoshot_meta.json").exists()

        # 2b. index 为空，通过 pvdata_url 拉取二进制时间索引
        pv_bytes = struct.pack(">13H", 0, 0, 10, 20, 30, 40, 50, 60, 70, 80, 90, 100, 110)
        pv_url = "https://i0.hdslb.com/bfs/videoshot/pv.bin"
        fetched_b: list[str] = []

        def fetch_b(url: str) -> bytes:
            fetched_b.append(url)
            if url == pv_url:
                return pv_bytes
            return sprite0

        vs_pv = VideoShot(
            images=["https://i0.hdslb.com/bfs/videoshot/s0.jpg"],
            index=[],
            pvdata_url="//i0.hdslb.com/bfs/videoshot/pv.bin",
            img_x_len=cols,
            img_y_len=rows,
            img_x_size=tw,
            img_y_size=th,
        )
        res_b = sample_videoshot(
            vs_pv,
            duration=120.0,
            out_dir=tmp_path / "pvdata",
            fetch_bytes=fetch_b,
            target_count=3,
            anchor_times=[30.0, 60.0, 90.0],
        )
        assert res_b.ok and res_b.source == "videoshot"
        assert pv_url in fetched_b
        assert [s.time for s in res_b.thumbs] == [30.0, 60.0, 90.0], [s.time for s in res_b.thumbs]

        # 2c. 尾部黑块扫描兜底：既无 index 又无 pvdata，12 格雪碧图只有前 5 格有效，后 7 格为纯黑填充
        tail_blank_styles = {i: ((0, 0, 0), (0, 0, 0)) for i in range(5, 12)}
        tail_sprite = _make_sprite_bytes(cols, rows, tw, th, tail_blank_styles)
        fetch_c_calls: list[str] = []

        def fetch_c(url: str) -> bytes:
            fetch_c_calls.append(url)
            return tail_sprite

        vs_no_idx = VideoShot(
            images=["https://i0.hdslb.com/bfs/videoshot/tail.jpg"],
            index=[],
            pvdata_url="",
            img_x_len=cols,
            img_y_len=rows,
            img_x_size=tw,
            img_y_size=th,
        )
        res_c = sample_videoshot(
            vs_no_idx,
            duration=100.0,
            out_dir=tmp_path / "blank_tail",
            fetch_bytes=fetch_c,
            target_count=6,
        )
        assert res_c.ok and res_c.source == "videoshot"
        # 必须识别出 real_tile_count == 5，映射到 [0, 20, 40, 60, 80]，绝不被黑块偷槽或拉偏到 41.6s！
        assert len(res_c.thumbs) == 5, f"期望 5 个非空瓦片，实际 {len(res_c.thumbs)}"
        assert [s.time for s in res_c.thumbs] == [0.0, 20.0, 40.0, 60.0, 80.0], [s.time for s in res_c.thumbs]
        # 尾张扫描后复用了内存缓存，不应重复下载同一雪碧图
        assert len(fetch_c_calls) == 1, f"重复下载尾张雪碧图: {fetch_c_calls}"

        # 2d. 多张雪碧图尾部黑块扫描（sheet0 满 12 格 + sheet1 仅前 3 格有效 = 15 格）
        sheet1_tail = _make_sprite_bytes(cols, rows, tw, th, {i: ((0, 0, 0), (0, 0, 0)) for i in range(3, 12)})
        vs_multi_tail = VideoShot(
            images=[
                "https://i0.hdslb.com/bfs/videoshot/m0.jpg",
                "https://i0.hdslb.com/bfs/videoshot/m1.jpg",
            ],
            index=[],
            pvdata_url="",
            img_x_len=cols,
            img_y_len=rows,
            img_x_size=tw,
            img_y_size=th,
        )
        res_d = sample_videoshot(
            vs_multi_tail,
            duration=150.0,
            out_dir=tmp_path / "multi_tail",
            fetch_bytes=lambda u: sheet1_tail if u.endswith("m1.jpg") else sprite1,
            target_count=6,
            anchor_times=[130.0, 140.0],
        )
        assert res_d.ok and len(res_d.thumbs) == 6
        # 15 格覆盖 150s -> 每格 10s，tile 13=130s, tile 14=140s 均被精准命中
        times_d = [s.time for s in res_d.thumbs]
        assert 130.0 in times_d and 140.0 in times_d, times_d
        assert max(times_d) <= 140.0

    print("  -> sample_videoshot 全部断言通过")


def test_selector_and_scene_times():
    print(">>> [测试 3] selector：dHash / 空白与加载屏检测 / analyze_changes / select_scene_times...")
    from PIL import Image, ImageDraw

    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)

        # 构造不同画面：纯黑、黑底小字加载屏、场景 A、场景 B（强对比变化）
        p_black = tmp_path / "black.jpg"
        Image.new("RGB", (320, 180), (0, 0, 0)).save(p_black)

        p_load = tmp_path / "loading.jpg"
        im_load = Image.new("RGB", (320, 180), (10, 12, 16))
        ImageDraw.Draw(im_load).rectangle([260, 156, 308, 170], fill=(230, 230, 230))
        im_load.save(p_load)

        p_solid_tip = tmp_path / "solid_tip.jpg"
        im_tip = Image.new("RGB", (320, 180), (240, 242, 245))
        ImageDraw.Draw(im_tip).rectangle([140, 84, 180, 96], fill=(40, 40, 40))
        im_tip.save(p_solid_tip)

        p_a = tmp_path / "scene_a.jpg"
        im_a = Image.new("RGB", (320, 180), (30, 60, 120))
        d_a = ImageDraw.Draw(im_a)
        for x in range(10, 310, 28):
            d_a.rectangle([x, 20, x + 14, 160], fill=(220, 160, 40))
        im_a.save(p_a)

        p_b = tmp_path / "scene_b.jpg"
        im_b = Image.new("RGB", (320, 180), (200, 70, 50))
        d_b = ImageDraw.Draw(im_b)
        for y in range(10, 170, 24):
            d_b.rectangle([20, y, 300, y + 10], fill=(30, 220, 200))
        im_b.save(p_b)

        assert is_blank_or_solid_frame(p_black)
        assert is_loading_or_uniform_frame(p_black)
        assert is_loading_or_uniform_frame(p_load)
        assert is_loading_or_uniform_frame(p_solid_tip)
        assert not is_blank_or_solid_frame(p_a)
        assert not is_loading_or_uniform_frame(p_a)
        assert not is_loading_or_uniform_frame(p_b)

        h_a = compute_dhash(p_a)
        h_b = compute_dhash(p_b)
        assert h_a is not None and h_b is not None
        assert hamming_distance(h_a, h_a) == 0
        assert hamming_distance(h_a, h_b) > 10

        diffs, brights = analyze_changes([p_a, p_a, p_b, p_black])
        assert len(diffs) == 4 and len(brights) == 4
        assert diffs[0] == 0.0 and diffs[1] == 0.0
        assert diffs[2] > 20.0
        assert brights[3] < 5.0

    # select_scene_times：空白重罚 + 锚点加权 + 去重
    times = [float(i) for i in range(0, 120, 2)]
    scores = [1.0] * len(times)
    bright = [120.0] * len(times)
    scores[10] = 85.0  # 20s 黑屏高像素差
    bright[10] = 4.0
    scores[40] = 90.0  # 80s 白屏高像素差
    bright[40] = 251.0

    sel = select_scene_times(
        times,
        scores,
        12,
        120,
        brightness=bright,
        anchor_times=[46.0, 92.0],
    )
    assert isinstance(sel, SceneSelection)
    assert len(sel.times) == 12
    assert len(set(sel.times)) == 12  # 无重复
    assert 20.0 not in sel.times and 80.0 not in sel.times
    assert 46.0 in sel.times and sel.reasons[sel.times.index(46.0)] == "锚点命中"
    assert 92.0 in sel.times and sel.reasons[sel.times.index(92.0)] == "锚点命中"

    assert plan_frame_count(180, text_chars=0, gameplay=True) >= 18
    assert hud_interval(180, max_sheets=6, cells_per_sheet=18) == round(180 / 108, 2)
    assert hud_sheet_count(180, 1.67, cells_per_sheet=18) == 6
    print("  -> selector 全部断言通过")


def test_gameplay_hud_and_event_selection():
    print(">>> [测试 4] gameplay_hud：裁切常数 / 多区域裁切 / 事件驱动选帧...")
    from PIL import Image

    # 常数规范校验
    assert HUD_CROP_VERSION == 4
    assert HUD_BOTTOM_FRACTION == (0.0, 0.76, 1.0, 0.24)
    assert HUD_TOP_FRACTION == (0.0, 0.0, 1.0, 0.17)
    assert HUD_PORTRAIT_FRACTION == (0.0, 0.74, 1.0, 0.26)
    assert hud_crop_fraction(False) == HUD_BOTTOM_FRACTION
    assert hud_crop_fraction(True) == HUD_PORTRAIT_FRACTION
    assert hud_top_fraction(False) == HUD_TOP_FRACTION

    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)

        # 4a. crop_frame_region（none / bottom / top / center / left / right / portrait）
        frame = tmp_path / "battle.jpg"
        img = Image.new("RGB", (1000, 600), (0, 0, 0))
        img.paste((220, 40, 40), (0, 100, 1000, 220))     # top
        img.paste((40, 200, 40), (0, 220, 500, 404))      # left
        img.paste((40, 60, 220), (500, 220, 1000, 404))   # right
        img.paste((230, 220, 40), (300, 240, 700, 360))   # center
        img.paste((35, 35, 45), (0, 404, 1000, 500))      # bottom 24% of 400 = 96px
        for x in range(560, 940, 14):
            img.paste((250, 250, 250), (x, 416, x + 6, 488))
        img.save(frame, quality=95)

        assert crop_frame_region(frame, "none") is None
        assert crop_frame_region(frame, "invalid") is None
        hud_p = crop_frame_region(frame, "bottom")
        assert hud_p and hud_p.exists() and hud_p.name == "battle_hud.jpg"
        assert crop_hud_frame(frame) == hud_p
        with Image.open(hud_p) as im_hud:
            # 24% bottom of 400px content = ~96px -> 2x upscale ~= 192px（不再被 18.5% 切掉技能费圆圈！）
            assert 170 <= im_hud.height <= 215, im_hud.size

        for reg, expected_name in [
            ("top", "battle_top.jpg"),
            ("center", "battle_center.jpg"),
            ("left", "battle_left.jpg"),
            ("right", "battle_right.jpg"),
        ]:
            out_r = crop_frame_region(frame, reg)
            assert out_r and out_r.exists() and out_r.name == expected_name

        # 竖屏 26% 底栏
        pframe = tmp_path / "portrait.jpg"
        pimg = Image.new("RGB", (200, 400), (20, 20, 20))
        pimg.paste((190, 50, 50), (0, 296, 200, 400))
        pimg.save(pframe)
        phud = crop_hud_frame(pframe)
        assert phud and phud.exists()
        with Image.open(phud) as pim:
            assert pim.width == 400 and 190 <= pim.height <= 220, pim.size

        # 4b. select_gameplay_event_frames：过滤加载/黑屏，保留底栏切卡与顶栏技能横幅事件
        samples: list[Sample] = []
        loading_times = {0.0, 1.0, 2.0, 28.0, 29.0}
        bottom_event_times = {8.0, 16.0}
        top_event_times = {12.0, 22.0}

        for t in range(30):
            tf = float(t)
            b_path = tmp_path / "h_bot" / f"{t:03d}.jpg"
            t_path = tmp_path / "h_top" / f"{t:03d}.jpg"
            if tf in loading_times:
                b_mode = "black" if t < 2 else "loading"
                t_mode = "black" if t < 2 else "loading"
            elif tf in bottom_event_times:
                b_mode = "cast_card"
                t_mode = "idle"
            elif tf in top_event_times:
                b_mode = "idle"
                t_mode = "skill_banner"
            else:
                b_mode = "idle"
                t_mode = "idle"
            _make_hud_bottom_image(b_path, mode=b_mode)
            _make_hud_top_image(t_path, mode=t_mode)
            samples.append(Sample(index=t + 1, time=tf, hud=b_path, hud_top=t_path))

        selected = select_gameplay_event_frames(samples, max_frames=12, duration=30.0)
        sel_times = [s.time for s in selected]
        assert len(selected) == 12, f"期望 12 帧，实际 {len(selected)}"
        assert sel_times == sorted(sel_times), f"结果未按时间升序: {sel_times}"
        # 加载屏/黑屏必须全部过滤
        assert not (set(sel_times) & loading_times), f"加载/黑屏帧未被过滤: {sel_times}"
        # 顶栏技能横幅与底栏技能释放事件必须全部命中！
        for evt in bottom_event_times | top_event_times:
            assert evt in sel_times, f"遗漏关键 UI 事件帧 {evt}s: {sel_times}"

        # estimate_content_box 剔除恒定上下黑边
        boxed_paths = []
        for idx in range(4):
            bp = tmp_path / f"box_{idx}.jpg"
            bim = Image.new("RGB", (320, 180), (0, 0, 0))
            bim.paste((150, 120, 90), (0, 36, 320, 144))
            bim.save(bp)
            boxed_paths.append(bp)
        box = estimate_content_box(boxed_paths)
        assert box is not None and box[1] > 0.1 and box[3] < 0.9, box

    print("  -> gameplay_hud 全部断言通过")


def test_compositor_sheets_and_boards():
    print(">>> [测试 5] compositor：双区游戏 HUD 拼板 / 评论附图高清单板 / 场景联表...")
    from PIL import Image

    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)

        # 5a. 18 帧双区 HUD 拼板（默认 3x6, cell_width=520 -> 总宽 1560px）
        dual_samples: list[Sample] = []
        for i in range(18):
            bp = _make_hud_bottom_image(
                tmp_path / "dual_b" / f"{i:02d}.jpg",
                width=1920,
                height=259,  # 1080 * 0.24
                mode="cast_card" if i % 4 == 0 else "idle",
            )
            tp = _make_hud_top_image(
                tmp_path / "dual_t" / f"{i:02d}.jpg",
                width=1920,
                height=184,  # 1080 * 0.17
                mode="skill_banner" if i % 3 == 0 else "idle",
            )
            dual_samples.append(Sample(index=i + 1, time=float(i * 3), hud=bp, hud_top=tp))

        dual_out = compose_gameplay_dual_hud_sheet(dual_samples, tmp_path / "dual_hud.jpg")
        assert dual_out and dual_out.exists()
        with Image.open(dual_out) as im_dual:
            assert im_dual.width == 1560, im_dual.size
            # 6 行，每格含标题栏(22) + 顶栏(>=44) + 分隔线(2) + 底栏(>=64) -> 总高应清晰充裕 (>= 1000px)
            assert 1000 <= im_dual.height <= 1700, im_dual.size

        # 5b. 缺 hud_top 时的优雅降级（仅底栏）
        bot_only = [Sample(index=i + 1, time=float(i * 2), hud=dual_samples[i].hud) for i in range(6)]
        fallback_out = compose_gameplay_dual_hud_sheet(bot_only, tmp_path / "dual_fallback.jpg")
        assert fallback_out and fallback_out.exists()
        with Image.open(fallback_out) as im_fb:
            assert im_fb.width == 1560
            # 6 帧只需 2 行，不应浪费 6 行黑边
            assert 200 <= im_fb.height <= 500, im_fb.size

        # 5c. 单区 compose_hud_sheet 与 compose_contact_sheet
        hud_sheet = compose_hud_sheet(bot_only, tmp_path / "legacy_hud.jpg")
        assert hud_sheet and hud_sheet.exists()
        scene_samples = []
        for i in range(6):
            sp = tmp_path / f"thumb_{i}.jpg"
            Image.new("RGB", (640, 360), (40 + i * 30, 80, 160)).save(sp)
            scene_samples.append(Sample(index=i + 1, time=float(i * 10), thumb=sp))
        cs = compose_contact_sheet(scene_samples, tmp_path / "contact.jpg")
        assert cs and cs.exists()
        with Image.open(cs) as im_cs:
            assert im_cs.size == (1920, 764), im_cs.size

        # 5d. compose_comment_image_board：5 张置顶附图（默认 max_per_board=6 -> 1 张 2x3 高清板）
        pinned_imgs: list[tuple[Path, str]] = []
        for i in range(5):
            ip = tmp_path / f"pin_{i + 1}.jpg"
            Image.new("RGB", (1280, 720), (30 + i * 40, 120, 200 - i * 25)).save(ip)
            pinned_imgs.append((ip, f"UP主置顶配装图 {i + 1}"))

        boards_6 = compose_comment_image_board(pinned_imgs, tmp_path / "comment_board.jpg")
        assert len(boards_6) == 1 and boards_6[0] == tmp_path / "comment_board.jpg"
        with Image.open(boards_6[0]) as b6:
            assert b6.size == (1600, 3 * (450 + 30)), b6.size

        # max_per_board=4：5 张拆分为 2 板（4 + 1），单格 960x540
        boards_4 = compose_comment_image_board(pinned_imgs, tmp_path / "board_split.jpg", max_per_board=4)
        assert len(boards_4) == 2
        assert boards_4[0].name == "board_split_1.jpg"
        assert boards_4[1].name == "board_split_2.jpg"
        with Image.open(boards_4[0]) as b4_1, Image.open(boards_4[1]) as b4_2:
            assert b4_1.size == (1920, 2 * (540 + 30)), b4_1.size
            assert b4_2.size == (960, 540 + 30), b4_2.size

        # 空输入或全不存在路径安全返回空列表
        assert compose_comment_image_board([(tmp_path / "missing.jpg", "x")], tmp_path / "empty.jpg") == []

    print("  -> compositor 全部断言通过")


def test_ffmpeg_filter_stream_and_extractor():
    print(">>> [测试 6] ffmpeg：build_filter_complex / sample_stream 降级与缓存 / MediaExtractor...")
    # 6a. build_filter_complex(dual_hud=True / False, portrait=True / False)
    fc_dual = build_filter_complex(1.0, 0.5, portrait=False, dual_hud=True)
    assert "[t]" in fc_dual and "[hb]" in fc_dual and "[ht]" in fc_dual, fc_dual
    assert "0.76" in fc_dual and "0.24" in fc_dual, fc_dual
    assert "0.17" in fc_dual, fc_dual

    fc_single = build_filter_complex(1.0, 0.5, portrait=False, dual_hud=False)
    assert "[t]" in fc_single and "[hb]" in fc_single and "[ht]" not in fc_single, fc_single
    assert "0.76" in fc_single and "0.24" in fc_single

    fc_portrait = build_filter_complex(1.0, 0.5, portrait=True, dual_hud=True)
    assert "0.74" in fc_portrait and "0.26" in fc_portrait and "0.16" in fc_portrait

    # 6b. sample_stream：三输出成功 + 缓存命中 + 三输出失败优雅回退两输出 -> 仅缩略图
    orig_run = ffmpeg_mod._run
    try:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            url = "https://upos-sz-mirror.bilivideo.com/test.m4s"

            # 非法协议拒绝
            bad_res = sample_stream("file:///etc/passwd", 60.0, tmp_path / "bad")
            assert not bad_res.ok and bad_res.error

            # 三输出成功
            run_cmds: list[list[str]] = []

            def fake_run_ok(cmd: list[str], timeout: int) -> tuple[int, str]:
                run_cmds.append(cmd)
                # 解析输出目录并写入合成帧
                for arg in cmd:
                    if arg.endswith("%05d.jpg"):
                        d = Path(arg).parent
                        d.mkdir(parents=True, exist_ok=True)
                        for idx in range(1, 5):
                            (d / f"{idx:05d}.jpg").write_bytes(b"fakejpg")
                return 0, ""

            ffmpeg_mod._run = fake_run_ok
            work_dual = tmp_path / "dual_ok"
            res1 = sample_stream(
                url,
                duration=20.0,
                out_dir=work_dual,
                thumb_fps=0.5,
                hud_interval=2.0,
                dual_hud=True,
                source_width=1920,
                source_height=1080,
            )
            assert res1.ok and res1.source == "ffmpeg"
            assert res1.thumb_count == 4 and res1.hud_count == 4
            assert all(s.hud and s.hud_top for s in res1.huds)
            assert "-map" in run_cmds[0] and "[hb]" in run_cmds[0] and "[ht]" in run_cmds[0]
            meta = json.loads((work_dual / "sample_meta.json").read_text(encoding="utf-8"))
            assert meta["crop_version"] == 4 and meta["dual_hud"] is True

            # 二次调用参数一致 -> 命中缓存（不再调用 ffmpeg）
            before_calls = len(run_cmds)
            res_cached = sample_stream(
                url,
                duration=20.0,
                out_dir=work_dual,
                thumb_fps=0.5,
                hud_interval=2.0,
                dual_hud=True,
                source_width=1920,
                source_height=1080,
            )
            assert res_cached.ok and res_cached.source == "cache"
            assert len(run_cmds) == before_calls
            assert all(s.hud and s.hud_top for s in res_cached.huds)

            # 三输出失败 -> 优雅回退两输出
            attempts: list[str] = []

            def fake_run_fallback_2(cmd: list[str], timeout: int) -> tuple[int, str]:
                if "[ht]" in cmd:
                    attempts.append("3-out-fail")
                    return 1, "mock 3-out fail"
                attempts.append("2-out-ok")
                for arg in cmd:
                    if arg.endswith("%05d.jpg"):
                        d = Path(arg).parent
                        d.mkdir(parents=True, exist_ok=True)
                        for idx in range(1, 4):
                            (d / f"{idx:05d}.jpg").write_bytes(b"fakejpg")
                return 0, ""

            ffmpeg_mod._run = fake_run_fallback_2
            res_fb2 = sample_stream(
                url,
                duration=20.0,
                out_dir=tmp_path / "fb2",
                thumb_fps=0.5,
                hud_interval=2.0,
                dual_hud=True,
            )
            assert attempts == ["3-out-fail", "2-out-ok"]
            assert res_fb2.ok and res_fb2.hud_count == 3
            assert all(s.hud and s.hud_top is None for s in res_fb2.huds)

            # 三输出与两输出均失败 -> 回退仅缩略图
            attempts3: list[str] = []

            def fake_run_fallback_1(cmd: list[str], timeout: int) -> tuple[int, str]:
                if "-filter_complex" in cmd:
                    attempts3.append("fc-fail")
                    return 1, "mock fc fail"
                attempts3.append("thumb-only-ok")
                for arg in cmd:
                    if arg.endswith("%05d.jpg"):
                        d = Path(arg).parent
                        d.mkdir(parents=True, exist_ok=True)
                        for idx in range(1, 3):
                            (d / f"{idx:05d}.jpg").write_bytes(b"fakejpg")
                return 0, ""

            ffmpeg_mod._run = fake_run_fallback_1
            res_fb1 = sample_stream(
                url,
                duration=20.0,
                out_dir=tmp_path / "fb1",
                thumb_fps=0.5,
                hud_interval=2.0,
                dual_hud=True,
            )
            assert attempts3 == ["fc-fail", "fc-fail", "thumb-only-ok"]
            assert res_fb1.ok and res_fb1.thumb_count == 2 and res_fb1.hud_count == 0
    finally:
        ffmpeg_mod._run = orig_run

    # 6c. MediaExtractor.extract_frame_range
    extractor = MediaExtractor()
    captured: list[dict] = []

    def fake_extract(video_stream_url, timestamps, out_dir, height=480, referer="", user_agent="", cookie=""):
        captured.append({"timestamps": list(timestamps), "height": height, "cookie": cookie})
        return [(Path(out_dir) / f"f_{i}.jpg", ts) for i, ts in enumerate(timestamps, start=1)]

    extractor.extract_frames = fake_extract
    with tempfile.TemporaryDirectory() as tmp:
        res_rng = extractor.extract_frame_range(
            "https://example.com/v.m4s", 10.0, 22.0, count=4, out_dir=Path(tmp), cookie="SESSDATA=1"
        )
        assert [t for _, t in res_rng] == [10.0, 14.0, 18.0, 22.0]
        assert captured[-1]["cookie"] == "SESSDATA=1"
        assert extractor.extract_frame_range("file:///bad.mp4", 0, 10, out_dir=Path(tmp)) == []

    print("  -> ffmpeg 全部断言通过")


def test_cache_lookup_and_cleanup():
    print(">>> [测试 7] cache：find_cached_frame（thumbs + videoshot）与 cleanup_old_frames...")
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)

        # 7a. thumbs 命中与容差边界
        w_thumb = root / "w_thumb"
        (w_thumb / "thumbs").mkdir(parents=True)
        for i in range(1, 6):
            (w_thumb / "thumbs" / f"{i:05d}.jpg").write_bytes(b"fake")
        (w_thumb / "sample_meta.json").write_text(json.dumps({"thumb_fps": 0.5, "duration": 10.0}), encoding="utf-8")

        hit = find_cached_frame(w_thumb, 5.4, tolerance=2.0)
        assert hit is not None and hit[0].name == "00004.jpg" and hit[1] == 6.0
        assert find_cached_frame(w_thumb, 5.4, tolerance=0.2) is None

        # 7b. videoshot 元数据命中
        w_vs = root / "w_vs"
        vs_dir = w_vs / "videoshot"
        vs_dir.mkdir(parents=True)
        (vs_dir / "00001.jpg").write_bytes(b"vs1")
        (vs_dir / "00002.jpg").write_bytes(b"vs2")
        (vs_dir / "videoshot_meta.json").write_text(
            json.dumps(
                {
                    "source": "videoshot",
                    "duration": 120.0,
                    "frames": [
                        {"file": "00001.jpg", "time": 24.5},
                        {"file": "00002.jpg", "time": 78.0},
                    ],
                }
            ),
            encoding="utf-8",
        )
        vs_hit = find_cached_frame(w_vs, 25.2, tolerance=2.0)
        assert vs_hit is not None and vs_hit[0].name == "00001.jpg" and vs_hit[1] == 24.5
        assert find_cached_frame(w_vs, 50.0, tolerance=2.0) is None

        # 7c. 同时存在 thumbs 与 videoshot 时择更近者（误差相等优先 thumbs）
        (w_vs / "thumbs").mkdir()
        (w_vs / "thumbs" / "00001.jpg").write_bytes(b"t0")
        (w_vs / "thumbs" / "00002.jpg").write_bytes(b"t25")
        (w_vs / "sample_meta.json").write_text(json.dumps({"thumb_fps": 0.04, "duration": 120.0}), encoding="utf-8")
        # thumb[1] 在 25.0s，vs[0] 在 24.5s -> 查询 25.0s 应命中 thumbs/00002.jpg
        both_hit = find_cached_frame(w_vs, 25.0, tolerance=2.0)
        assert both_hit is not None and both_hit[0].parent.name == "thumbs" and both_hit[1] == 25.0

        # 7d. cleanup_old_frames 始终保留 keep_key 且总数不超过 max_dirs
        cache_root = root / "frames_cache"
        cache_root.mkdir()
        now = time.time()
        for idx in range(6):
            d = cache_root / f"BV_old_{idx}"
            d.mkdir()
            (d / "dummy.jpg").write_bytes(b"x")
            os.utime(d, (now - (10 - idx) * 60, now - (10 - idx) * 60))

        # 故意保留最旧的 BV_old_0，限制 max_dirs=3
        cleanup_old_frames(cache_root, keep_key="BV_old_0", max_dirs=3)
        remaining = sorted(d.name for d in cache_root.iterdir() if d.is_dir())
        assert "BV_old_0" in remaining
        assert len(remaining) == 3
        assert remaining == ["BV_old_0", "BV_old_4", "BV_old_5"], remaining

    print("  -> cache 全部断言通过")


def run_all_tests():
    print("=" * 60)
    print("开始执行 v2.0 core.vision 视觉子系统全量离线单测...")
    print("=" * 60)
    test_parse_pvdata_timestamps()
    test_sample_videoshot_pvdata_and_blank_tail()
    test_selector_and_scene_times()
    test_gameplay_hud_and_event_selection()
    test_compositor_sheets_and_boards()
    test_ffmpeg_filter_stream_and_extractor()
    test_cache_lookup_and_cleanup()
    print("=" * 60)
    print("[PASS] All v2.0 core.vision tests passed successfully!")
    print("=" * 60)


if __name__ == "__main__":
    run_all_tests()
