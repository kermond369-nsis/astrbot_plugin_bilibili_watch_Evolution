"""画面选点 / videoshot 雪碧图 / 区域裁切 / 帧缓存 / 区间连拍 离线单测（无网络、无 ffmpeg）。

覆盖：
1. select_scene_times：4 参向后兼容、黑屏/过曝重罚、全空白兜底、锚点加权与「锚点命中」理由；
2. sample_videoshot：对象与 dict 输入、协议补全、按需只下所需雪碧图、锚点优先 + 跳过首尾 3% 均匀覆盖、
   空白/纯色瓦片过滤、越界雪碧图/异常兜底、以及与 compose_contact_sheet 的串联；
3. crop_frame_region & crop_hud_frame：none/bottom/top/center/left/right 区域裁切、缩放尺寸、像素内容校验与竖屏兼容；
4. find_cached_frame：sample_meta.json + thumbs 命中、容差边界、缺文件/坏配置安全返回 None；
5. MediaExtractor.extract_frame_range：URL 白名单校验、count 1..6 夹逼、起止反转/相等、均匀时间戳及 Header/Cookie 透传。
"""

from __future__ import annotations

import io
import json
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

STUB_ROOT = PROJECT_ROOT / "tests" / "stub"
if str(STUB_ROOT) not in sys.path:
    sys.path.insert(0, str(STUB_ROOT))

from core.cleaner.frame_filter import is_blank_or_solid_frame
from core.client.media_extractor import MediaExtractor
from core.media.frame_plan import SceneSelection, select_scene_times
from core.media.sampler import (
    SamplingResult,
    compose_contact_sheet,
    crop_frame_region,
    crop_hud_frame,
    find_cached_frame,
    sample_videoshot,
)


@dataclass
class _FakeVideoShot:
    images: list[str]
    index: list[int]
    img_x_len: int = 10
    img_y_len: int = 10
    img_x_size: int = 160
    img_y_size: int = 90


def _make_sprite_bytes(
    cols: int,
    rows: int,
    tile_w: int,
    tile_h: int,
    tile_styles: dict[int, tuple[tuple[int, int, int], tuple[int, int, int]]],
) -> bytes:
    """用 PIL 构造一张合成雪碧图，返回 JPEG bytes。

    tile_styles[local_idx] = (color_left, color_right)：
    - 若两色相同，则该瓦片为纯色/黑屏/白屏，应被 is_blank_or_solid_frame 过滤；
    - 若两色高对比度不同，则为有效有纹理瓦片。
    """
    from PIL import Image

    sheet = Image.new("RGB", (cols * tile_w, rows * tile_h), (0, 0, 0))
    for local_idx in range(cols * rows):
        r = local_idx // cols
        c = local_idx % cols
        x0, y0 = c * tile_w, r * tile_h
        c1, c2 = tile_styles.get(local_idx, ((200, 80, 40), (30, 50, 170)))
        half = tile_w // 2
        sheet.paste(c1, (x0, y0, x0 + half, y0 + tile_h))
        sheet.paste(c2, (x0 + half, y0, x0 + tile_w, y0 + tile_h))
    buf = io.BytesIO()
    sheet.save(buf, format="JPEG", quality=92)
    return buf.getvalue()


def test_select_scene_times_upgrades():
    print(">>> [测试 1] select_scene_times 兼容、黑屏/过曝重罚与锚点加权...")
    # 1a. 4 参数旧调用 100% 向后兼容
    times = [float(i) for i in range(0, 120, 2)]
    scores = [0.0] * len(times)
    scores[10] = 50.0  # 20s
    scores[40] = 40.0  # 80s
    compat = select_scene_times(times, scores, 12, 120)
    assert isinstance(compat, SceneSelection)
    assert len(compat.times) == 12
    assert any(abs(t - 20.0) <= 0.1 for t in compat.times)
    assert any(abs(t - 80.0) <= 0.1 for t in compat.times)
    assert "锚点命中" not in compat.reasons

    # 1b. 黑屏 (<18) 与过曝白屏 (>245) 即使像素差极大，也被非空白候选击败
    scores_b = [1.0] * len(times)
    bright_b = [120.0] * len(times)
    scores_b[10] = 85.0   # 20s 黑屏转场，像素差极大
    bright_b[10] = 5.0    # < 18.0
    scores_b[40] = 90.0   # 80s 纯白闪屏
    bright_b[40] = 250.0  # > 245.0
    picked_clean = select_scene_times(times, scores_b, 12, 120, brightness=bright_b)
    assert len(picked_clean.times) == 12
    assert 20.0 not in picked_clean.times, f"黑屏帧 20s 不应被选中: {picked_clean.times}"
    assert 80.0 not in picked_clean.times, f"过曝帧 80s 不应被选中: {picked_clean.times}"

    # 1c. 整个箱子全为黑屏时仍正常兜底选出帧，不丢箱
    all_dark = [4.0] * len(times)
    picked_dark = select_scene_times(times, scores, 12, 120, brightness=all_dark)
    assert len(picked_dark.times) == 12, f"全暗兜底帧数异常: {len(picked_dark.times)}"

    # 1d. 锚点加权：平坦变化分下命中锚点并标注「锚点命中」
    flat_scores = [0.0] * len(times)
    picked_anchor = select_scene_times(
        times, flat_scores, 12, 120, anchor_times=[46.0, 92.0]
    )
    assert 46.0 in picked_anchor.times, f"未命中 46s 锚点: {picked_anchor.times}"
    assert 92.0 in picked_anchor.times, f"未命中 92s 锚点: {picked_anchor.times}"
    idx_46 = picked_anchor.times.index(46.0)
    idx_92 = picked_anchor.times.index(92.0)
    assert picked_anchor.reasons[idx_46] == "锚点命中", picked_anchor.reasons[idx_46]
    assert picked_anchor.reasons[idx_92] == "锚点命中", picked_anchor.reasons[idx_92]

    # 1e. 锚点加权（+25）可以压过同箱里的中等变化分（15），但压不过远超加权的超大变化分（80）
    comp_scores = [0.0] * len(times)
    # bin containing 42..50: 42s has score=15, 46s has score=0 + anchor(+25) -> 46s wins
    comp_scores[21] = 15.0  # 42s
    # bin containing 70..78: 72s has score=80, 76s has score=0 + anchor(+25) -> 72s still wins
    comp_scores[36] = 80.0  # 72s
    picked_comp = select_scene_times(
        times, comp_scores, 12, 120, anchor_times=[46.0, 76.0]
    )
    assert 46.0 in picked_comp.times, f"锚点应压过中等变化分: {picked_comp.times}"
    assert picked_comp.reasons[picked_comp.times.index(46.0)] == "锚点命中"
    assert 72.0 in picked_comp.times, f"超大变化分应保持胜出: {picked_comp.times}"
    assert picked_comp.reasons[picked_comp.times.index(72.0)] == "画面变化"

    # 1f. 黑屏帧即使踩在锚点上，只要箱内有非黑屏帧，仍避开黑屏
    bright_anchor = [120.0] * len(times)
    bright_anchor[23] = 3.0  # 46s 为纯黑
    picked_no_dark_anchor = select_scene_times(
        times, flat_scores, 12, 120, brightness=bright_anchor, anchor_times=[46.0]
    )
    assert 46.0 not in picked_no_dark_anchor.times

    # 1g. 空输入安全返回
    assert select_scene_times([], [], 6, 60).times == []
    print("  -> select_scene_times 全部断言通过")


def test_sample_videoshot():
    print(">>> [测试 2] sample_videoshot 雪碧图按需下载、裁切、过滤与联表拼接...")
    from PIL import Image

    cols, rows, tw, th = 4, 3, 80, 45  # 每张雪碧图 12 格，共 3 张 = 36 格，每 5s 一格 (0..175s)
    index = [i * 5 for i in range(36)]
    urls = [
        "//i0.hdslb.com/bfs/videoshot/sheet0.jpg",
        "https://i0.hdslb.com/bfs/videoshot/sheet1.jpg",
        "https://i0.hdslb.com/bfs/videoshot/sheet2.jpg",
    ]

    # 在 sheet0 的 tile 1 (5s) 放纯黑、tile 2 (10s) 放纯白、tile 3 (15s) 放纯灰
    s0_styles = {
        1: ((0, 0, 0), (0, 0, 0)),
        2: ((255, 255, 255), (255, 255, 255)),
        3: ((128, 128, 128), (128, 128, 128)),
    }
    sprites = {
        "https://i0.hdslb.com/bfs/videoshot/sheet0.jpg": _make_sprite_bytes(cols, rows, tw, th, s0_styles),
        "https://i0.hdslb.com/bfs/videoshot/sheet1.jpg": _make_sprite_bytes(cols, rows, tw, th, {}),
        "https://i0.hdslb.com/bfs/videoshot/sheet2.jpg": _make_sprite_bytes(cols, rows, tw, th, {}),
    }

    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)

        # 2a. 按需下载：3 个锚点都在 sheet0，target_count=3 -> 只应下载 sheet0，绝不碰 sheet1/sheet2
        fetched: list[str] = []

        def fake_fetch(url: str) -> bytes:
            fetched.append(url)
            return sprites[url]

        vs_dict = {
            "images": urls,
            "index": index,
            "img_x_len": cols,
            "img_y_len": rows,
            "img_x_size": tw,
            "img_y_size": th,
        }
        res_lazy = sample_videoshot(
            vs_dict,
            duration=180.0,
            out_dir=tmp_path / "lazy",
            fetch_bytes=fake_fetch,
            target_count=3,
            anchor_times=[20.0, 30.0, 40.0],
        )
        assert isinstance(res_lazy, SamplingResult) and res_lazy.ok
        assert fetched == ["https://i0.hdslb.com/bfs/videoshot/sheet0.jpg"], f"多余下载: {fetched}"
        assert [s.time for s in res_lazy.thumbs] == [20.0, 30.0, 40.0]
        assert all(s.thumb and s.thumb.parent.name == "videoshot" and s.thumb.exists() for s in res_lazy.thumbs)

        # 2b. 空白/纯色瓦片过滤（5s 黑 / 10s 白 / 15s 灰 全过滤，仅留 25s 彩色）
        res_blank = sample_videoshot(
            vs_dict,
            duration=180.0,
            out_dir=tmp_path / "blank",
            fetch_bytes=lambda u: sprites[u],
            target_count=4,
            anchor_times=[5.0, 10.0, 15.0, 25.0],
        )
        assert res_blank.ok
        assert [s.time for s in res_blank.thumbs] == [25.0], f"空白帧未过滤干净: {[s.time for s in res_blank.thumbs]}"
        saved_files = list((tmp_path / "blank" / "videoshot").glob("*.jpg"))
        assert len(saved_files) == 1 and not is_blank_or_solid_frame(saved_files[0])

        # 2c. 对象输入 + 锚点优先 + 均匀覆盖跳过首尾 3% + 串联 compose_contact_sheet
        vs_obj = _FakeVideoShot(
            images=urls,
            index=index,
            img_x_len=cols,
            img_y_len=rows,
            img_x_size=tw,
            img_y_size=th,
        )
        res_full = sample_videoshot(
            vs_obj,
            duration=180.0,
            out_dir=tmp_path / "full",
            fetch_bytes=lambda u: sprites[u],
            target_count=8,
            anchor_times=[85.0, 145.0],
        )
        assert res_full.ok
        times_out = [s.time for s in res_full.thumbs]
        assert 85.0 in times_out and 145.0 in times_out, f"锚点缺失: {times_out}"
        assert 0.0 not in times_out and 175.0 not in times_out, f"未跳过首尾 3%: {times_out}"
        assert times_out == sorted(times_out), f"时间未升序: {times_out}"
        sheet_path = compose_contact_sheet(res_full.thumbs, tmp_path / "vs_sheet.jpg")
        assert sheet_path and sheet_path.exists()
        with Image.open(sheet_path) as img:
            assert img.size == (1920, 764), img.size

        # 2d. 较矮的尾张雪碧图（实际只有 1 行）不越界崩溃
        short_sprite = _make_sprite_bytes(cols, 1, tw, th, {})
        res_short = sample_videoshot(
            {
                "images": ["https://i0.hdslb.com/bfs/videoshot/short.jpg"],
                "index": [i * 5 for i in range(12)],
                "img_x_len": cols,
                "img_y_len": rows,
                "img_x_size": tw,
                "img_y_size": th,
            },
            duration=60.0,
            out_dir=tmp_path / "short",
            fetch_bytes=lambda _u: short_sprite,
            target_count=12,
        )
        assert res_short.ok and len(res_short.thumbs) == 4, f"尾图截断处理异常: {len(res_short.thumbs)}"

        # 2e. 异常输入与非 http(s) URL 拦截
        called_bad = []
        res_bad_url = sample_videoshot(
            {"images": ["file:///etc/passwd"], "index": [0, 5]},
            duration=10.0,
            out_dir=tmp_path / "bad_url",
            fetch_bytes=lambda u: called_bad.append(u) or b"",
        )
        assert not res_bad_url.ok and not called_bad
        assert not sample_videoshot(None, 60.0, tmp_path / "none", lambda _u: b"").ok
        assert not sample_videoshot({"images": [], "index": []}, 60.0, tmp_path / "empty", lambda _u: b"").ok

        def boom(_url: str) -> bytes:
            raise RuntimeError("network error")

        res_err = sample_videoshot(vs_dict, 180.0, tmp_path / "err", boom, target_count=3)
        assert not res_err.ok and res_err.error

    print("  -> sample_videoshot 全部断言通过")


def test_crop_frame_region():
    print(">>> [测试 3] crop_frame_region 多区域裁切与 crop_hud_frame 兼容性...")
    from PIL import Image

    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)

        # 构造 1000x600 带上下黑边（0..100 与 500..600）的横屏帧，内容区 100..500 (高 400)
        frame = tmp_path / "scene.jpg"
        img = Image.new("RGB", (1000, 600), (0, 0, 0))
        img.paste((220, 40, 40), (0, 100, 1000, 220))     # top 30% -> 红
        img.paste((40, 200, 40), (0, 220, 500, 420))      # left mid -> 绿
        img.paste((40, 60, 220), (500, 220, 1000, 420))   # right mid -> 蓝
        img.paste((230, 220, 40), (300, 240, 700, 360))   # center -> 黄
        img.paste((40, 40, 40), (0, 420, 1000, 500))      # bottom HUD 底色
        for x in range(620, 920, 12):
            img.paste((250, 250, 250), (x, 435, x + 5, 485))  # 右侧 HUD 强边缘
        img.save(frame, quality=95)

        # 3a. "none" 与非法区域返回 None
        assert crop_frame_region(frame, "none") is None
        assert crop_frame_region(frame, "unknown") is None

        # 3b. "bottom" 与 crop_hud_frame 完全一致
        hud_a = crop_frame_region(frame, "bottom")
        assert hud_a and hud_a.exists() and hud_a.name == "scene_hud.jpg"
        with Image.open(hud_a) as im_a:
            size_a = im_a.size
        hud_b = crop_hud_frame(frame)
        assert hud_b == hud_a
        with Image.open(hud_b) as im_b:
            assert im_b.size == size_a

        # 3c. "top": 内容区顶部 30% 放大 2 倍，避开顶部黑边且命中红色区
        top_p = crop_frame_region(frame, "top")
        assert top_p and top_p.exists() and top_p.name == "scene_top.jpg"
        with Image.open(top_p) as im_top:
            assert im_top.width == 2000 and 220 <= im_top.height <= 280, im_top.size
            r, g, b = im_top.getpixel((im_top.width // 2, im_top.height // 2))
            assert r > 170 and g < 90 and b < 90, f"top 像素偏离红色区: {(r, g, b)}"

        # 3d. "center": 中央 60%x60% 放大 1.5 倍，命中黄色中心区
        center_p = crop_frame_region(frame, "center")
        assert center_p and center_p.exists() and center_p.name == "scene_center.jpg"
        with Image.open(center_p) as im_c:
            assert im_c.width == 900 and 340 <= im_c.height <= 400, im_c.size
            r, g, b = im_c.getpixel((im_c.width // 2, im_c.height // 2))
            assert r > 180 and g > 170 and b < 90, f"center 像素偏离黄色区: {(r, g, b)}"

        # 3e. "left" / "right": 左右 50% 宽 x 中部 70% 高 放大 1.5 倍
        left_p = crop_frame_region(frame, "left")
        assert left_p and left_p.exists() and left_p.name == "scene_left.jpg"
        with Image.open(left_p) as im_l:
            assert im_l.width == 750 and 400 <= im_l.height <= 460, im_l.size
            r, g, b = im_l.getpixel((120, im_l.height // 2))
            assert g > 150 and r < 90 and b < 90, f"left 像素偏离绿色区: {(r, g, b)}"

        right_p = crop_frame_region(frame, "right")
        assert right_p and right_p.exists() and right_p.name == "scene_right.jpg"
        with Image.open(right_p) as im_r:
            assert im_r.width == 750 and 400 <= im_r.height <= 460, im_r.size
            r, g, b = im_r.getpixel((im_r.width - 120, im_r.height // 2))
            assert b > 150 and r < 90 and g < 100, f"right 像素偏离蓝色区: {(r, g, b)}"

        # 3f. 竖屏底栏回归
        portrait_frame = tmp_path / "portrait.jpg"
        pimg = Image.new("RGB", (200, 400), (20, 20, 20))
        pimg.paste((180, 40, 40), (0, 300, 200, 400))
        pimg.save(portrait_frame)
        p_hud = crop_hud_frame(portrait_frame)
        assert p_hud and p_hud.exists()
        with Image.open(p_hud) as out:
            assert out.width == 400 and 180 <= out.height <= 220, out.size

    print("  -> crop_frame_region 全部断言通过")


def test_find_cached_frame():
    print(">>> [测试 4] find_cached_frame 本地缩略图缓存命中与容差校验...")
    with tempfile.TemporaryDirectory() as tmp:
        workdir = Path(tmp)
        assert find_cached_frame(workdir, 4.0) is None  # 缺 meta 与 thumbs

        thumb_dir = workdir / "thumbs"
        thumb_dir.mkdir()
        for i in range(1, 6):
            (thumb_dir / f"{i:05d}.jpg").write_bytes(b"fakejpg")

        # thumb_fps = 0.5 -> 时间点为 0.0, 2.0, 4.0, 6.0, 8.0
        meta_path = workdir / "sample_meta.json"
        meta_path.write_text(json.dumps({"thumb_fps": 0.5, "duration": 10.0}), encoding="utf-8")

        hit_exact = find_cached_frame(workdir, 4.0, tolerance=2.0)
        assert hit_exact is not None
        assert hit_exact[0].name == "00003.jpg" and hit_exact[1] == 4.0

        hit_near = find_cached_frame(workdir, 5.4, tolerance=2.0)
        assert hit_near is not None
        assert hit_near[0].name == "00004.jpg" and hit_near[1] == 6.0

        hit_edge = find_cached_frame(workdir, 10.0, tolerance=2.0)
        assert hit_edge is not None
        assert hit_edge[0].name == "00005.jpg" and hit_edge[1] == 8.0

        assert find_cached_frame(workdir, 10.5, tolerance=2.0) is None
        assert find_cached_frame(workdir, 5.4, tolerance=0.2) is None

        # 坏 JSON 或 thumb_fps <= 0 优雅返回 None
        meta_path.write_text("{bad json", encoding="utf-8")
        assert find_cached_frame(workdir, 4.0) is None
        meta_path.write_text(json.dumps({"thumb_fps": 0}), encoding="utf-8")
        assert find_cached_frame(workdir, 4.0) is None

    print("  -> find_cached_frame 全部断言通过")


def test_extract_frame_range():
    print(">>> [测试 5] MediaExtractor.extract_frame_range 参数校验、区间切分与透传...")
    extractor = MediaExtractor()
    calls: list[dict] = []

    def fake_extract_frames(
        video_stream_url,
        timestamps,
        out_dir,
        height=480,
        referer="https://www.bilibili.com/",
        user_agent="",
        cookie="",
    ):
        calls.append(
            {
                "url": video_stream_url,
                "timestamps": list(timestamps),
                "out_dir": out_dir,
                "height": height,
                "referer": referer,
                "user_agent": user_agent,
                "cookie": cookie,
            }
        )
        return [(Path(out_dir) / f"f_{i}.jpg", ts) for i, ts in enumerate(timestamps, start=1)]

    extractor.extract_frames = fake_extract_frames

    with tempfile.TemporaryDirectory() as tmp:
        out = Path(tmp) / "burst"
        url = "https://upos-sz-mirror.bilivideo.com/demo.m4s"

        # 5a. 标准区间 + Header/Cookie 透传
        res = extractor.extract_frame_range(
            url,
            10.0,
            22.0,
            count=4,
            out_dir=out,
            height=720,
            referer="https://www.bilibili.com/video/BV1xx",
            user_agent="TestUA/1.0",
            cookie="SESSDATA=abc; bili_jct=xyz",
        )
        assert [t for _, t in res] == [10.0, 14.0, 18.0, 22.0]
        assert calls[-1]["height"] == 720
        assert calls[-1]["referer"] == "https://www.bilibili.com/video/BV1xx"
        assert calls[-1]["user_agent"] == "TestUA/1.0"
        assert calls[-1]["cookie"] == "SESSDATA=abc; bili_jct=xyz"
        assert calls[-1]["out_dir"] == out

        # 5b. count 夹逼到 1..6
        res_hi = extractor.extract_frame_range(url, 0.0, 50.0, count=20, out_dir=out)
        assert [t for _, t in res_hi] == [0.0, 10.0, 20.0, 30.0, 40.0, 50.0]

        res_lo = extractor.extract_frame_range(url, 10.0, 20.0, count=0, out_dir=out)
        assert [t for _, t in res_lo] == [15.0]

        res_neg = extractor.extract_frame_range(url, 10.0, 20.0, count=-3, out_dir=out)
        assert [t for _, t in res_neg] == [15.0]

        # 5c. 起止反转与相等
        res_swap = extractor.extract_frame_range(url, 30.0, 20.0, count=3, out_dir=out)
        assert [t for _, t in res_swap] == [20.0, 25.0, 30.0]

        res_eq = extractor.extract_frame_range(url, 18.5, 18.5, count=4, out_dir=out)
        assert [t for _, t in res_eq] == [18.5]

        # 5d. 负起始时间归零
        res_neg_start = extractor.extract_frame_range(url, -5.0, 10.0, count=3, out_dir=out)
        assert [t for _, t in res_neg_start] == [0.0, 5.0, 10.0]

        # 5e. 非 http(s) URL 直接拒绝，不调用 extract_frames
        before = len(calls)
        assert extractor.extract_frame_range("file:///tmp/a.mp4", 0, 10, out_dir=out) == []
        assert extractor.extract_frame_range("rtmp://example.com/live", 0, 10, out_dir=out) == []
        assert extractor.extract_frame_range("", 0, 10, out_dir=out) == []
        assert len(calls) == before

    print("  -> extract_frame_range 全部断言通过")


def run_all_tests():
    print("=" * 56)
    print("开始执行 media-vision 多模态视觉与采样增强离线单测...")
    print("=" * 56)
    test_select_scene_times_upgrades()
    test_sample_videoshot()
    test_crop_frame_region()
    test_find_cached_frame()
    test_extract_frame_range()
    print("=" * 56)
    print("[PASS] All media-vision tests passed successfully!")
    print("=" * 56)


if __name__ == "__main__":
    run_all_tests()
