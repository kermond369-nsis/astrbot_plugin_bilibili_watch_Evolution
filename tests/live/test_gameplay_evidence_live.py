"""真实 B 站游戏视频的画面证据链路联调（v2.0 架构，不调用 LLM）。

验证：元数据/标签 -> 字幕可信度 -> 门控（gameplay）-> 1080P30 单次解码采样 -> 场景联表 + 双区事件 HUD 时间带。

用法：
    python tests/live/test_gameplay_evidence_live.py
    BILI_TEST_BVID=BV1MwxY63Eu9 python tests/live/test_gameplay_evidence_live.py

需要 ffmpeg（系统 PATH 或 FFMPEG_PATH），建议配置 SESSDATA（BILI_SESSDATA）以获取 1080P。
"""

import os
import sys
import time
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[2]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from core.bili import BiliClient
from core.ingest import run_ingest_pipeline
from core.models import StreamPurpose
from core.profiles import GatingRouter
from core.vision import (
    MediaExtractor,
    analyze_changes,
    compose_contact_sheet,
    compose_gameplay_dual_hud_sheet,
    compose_hud_sheet,
    hud_interval,
    sample_stream,
    select_gameplay_event_frames,
    select_scene_times,
)


def run() -> None:
    bvid = os.environ.get("BILI_TEST_BVID", "BV1MwxY63Eu9")
    sessdata = os.environ.get("BILI_SESSDATA", "").strip()
    client = BiliClient(sessdata=sessdata)

    print("1. 元数据与标签...")
    meta = client.get_video_meta(bvid)
    print(f"   {meta.title} | {meta.duration}s | tname={meta.tname} | tags={meta.tags}")

    print("2. 字幕/评论/弹幕...")
    track = client.get_subtitle_track(meta.bvid, meta.cid)
    comments = client.get_comments(meta.aid, 40)
    danmaku = client.get_danmaku(meta.cid)
    bundle = run_ingest_pipeline(meta, track.items, comments, danmaku, subtitle_track=track)
    trust = bundle.subtitle_trust
    print(f"   字幕: {track.source}/{len(track.items)} -> 可信度 {trust.level if trust else 'none'}")
    print(f"   评论: {len(comments)} | 评论附图: {len(bundle.comment_images)} | 文字轴候选: {len(bundle.axis_comments)}")

    print("3. 门控...")
    plan = GatingRouter().decide(bundle)
    print(
        f"   {plan.category.value}/{plan.mode.value} gameplay={plan.gameplay} "
        f"dual_hud={plan.need_dual_hud} frames={plan.target_frame_count}"
    )
    assert plan.gameplay, "该视频未被识别为游戏实况；可用 BILI_TEST_BVID 换一个样本"

    print("4. 单次解码采样 (SHARP_1080P30)...")
    info = client.get_stream_info(meta.bvid, meta.cid, purpose=StreamPurpose.SHARP_1080P30)
    print(f"   stream {info.width}x{info.height}@{info.fps}fps audio={'yes' if info.audio_url else 'no'}")
    headers = client.media_headers()
    workdir = PROJECT_ROOT / "tests" / "temp_frames" / meta.bvid
    cells_per_sheet = 18 if plan.need_dual_hud else 32
    gap = hud_interval(meta.duration, plan.hud_max_sheets, cells_per_sheet) if plan.need_hud else 0.0
    t0 = time.time()
    sampling = sample_stream(
        info.video_url,
        meta.duration,
        workdir,
        MediaExtractor(os.environ.get("FFMPEG_PATH", "")).get_ffmpeg_exe(),
        headers.get("Referer", ""),
        headers.get("User-Agent", ""),
        headers.get("Cookie", ""),
        None,
        gap,
        dual_hud=plan.need_dual_hud,
    )
    print(f"   thumbs={sampling.thumb_count} huds={sampling.hud_count} in {time.time() - t0:.1f}s")
    assert sampling.ok, f"采样失败: {sampling.error}"

    print("5. 联表与双区 HUD 时间带...")
    changes, brightness = analyze_changes([s.thumb for s in sampling.thumbs])
    picked = select_scene_times(
        [s.time for s in sampling.thumbs],
        changes,
        plan.target_frame_count,
        meta.duration,
        brightness=brightness,
    )
    by_time = {round(s.time, 1): s for s in sampling.thumbs}
    chosen = [by_time.get(round(t, 1)) or min(sampling.thumbs, key=lambda s: abs(s.time - t)) for t in picked.times]
    sheets = []
    for no, start in enumerate(range(0, len(chosen), 6), start=1):
        path = compose_contact_sheet(chosen[start : start + 6], workdir / f"scene_{no:02d}.jpg")
        if path:
            sheets.append(path)

    hud_samples = select_gameplay_event_frames(sampling.huds, plan.hud_max_sheets * cells_per_sheet)
    for no, start in enumerate(range(0, len(hud_samples), cells_per_sheet), start=1):
        group = hud_samples[start : start + cells_per_sheet]
        if plan.need_dual_hud:
            path = compose_gameplay_dual_hud_sheet(group, workdir / f"dual_hud_{no:02d}.jpg")
        else:
            path = compose_hud_sheet(group, workdir / f"hud_{no:02d}.jpg")
        if path:
            sheets.append(path)
    assert sheets, "没有生成任何证据图"
    for path in sheets:
        print(f"   {path.name} {path.stat().st_size // 1024}KB")
    print(f"[PASS] 生成 {len(sheets)} 张证据图：{workdir}")


if __name__ == "__main__":
    run()
