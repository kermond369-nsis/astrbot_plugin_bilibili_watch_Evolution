"""LLM 工具处理器（core.bot.tools）：bilibili_watch / bilibili_transcript / bilibili_frame / bilibili_up。"""

from __future__ import annotations

import base64
import time
from pathlib import Path
from typing import Any

from astrbot.api import logger
from astrbot.api.message_components import Image
from astrbot.core.message.message_event_result import MessageChain

from core.bili.api import extract_page_number
from core.bili.up import UpProfile, fetch_up_profile, normalize_up_query, search_up_by_name
from core.bot.triggers import extract_user_question
from core.engine.guard import ActiveJob
from core.models import Sample, StreamPurpose, TimeBudget
from core.utils.timecode import format_time_point, parse_time_point
from core.vision.cache import find_cached_frame
from core.vision.compositor import compose_contact_sheet
from core.vision.gameplay_hud import crop_frame_region

LOG = "[预知眼]"
VALID_FRAME_REGIONS = ("none", "bottom", "top", "center", "left", "right")


def format_up_profile(profile: UpProfile) -> str:
    """格式化单个 UP 主完整主页信息与近期投稿。"""
    lines = [
        f"【UP 主：{profile.name}】（UID: {profile.uid}）",
        f"• 等级: LV{profile.level} | 粉丝数: {profile.fans} | 投稿数: {profile.archive_count}",
        f"• 签名: {profile.sign or '（无个性签名）'}",
    ]
    if profile.recent_archives:
        lines.append("• 近期投稿:")
        for arc in profile.recent_archives:
            lines.append(f"  - {arc}")
    return "\n".join(lines)


def format_up_candidates(keyword: str, candidates: list[dict[str, Any]], *, command_hint: bool = False) -> str:
    """格式化按昵称搜索得到的多位 UP 主候选清单，避免模型误猜。"""
    lines = [f"找到多位昵称匹配「{keyword}」的 UP 主："]
    for idx, item in enumerate(candidates, start=1):
        uid = item.get("uid", 0)
        name = item.get("name", "")
        fans = item.get("fans", 0)
        videos = item.get("videos", 0)
        verify = str(item.get("official_verify") or "").strip()
        sign = str(item.get("sign") or "").strip()
        extra = f"｜认证: {verify}" if verify else (f"｜简介: {sign[:40]}" if sign else "")
        lines.append(f"{idx}. {name}（UID: {uid}｜粉丝: {fans}｜投稿: {videos}{extra}）")
    if command_hint:
        lines.append("请使用 /看主页 <UID> 查看指定 UP 主的完整主页与近期投稿。")
    else:
        lines.append("请确认目标 UID 后，再次调用 `bilibili_up` 传入精确 UID 获取完整主页与近期投稿。")
    return "\n".join(lines)


async def tool_watch(plugin: Any, event: Any, bvid: str, question: str = "") -> str:
    """`bilibili_watch` 工具：看一个 B 站视频并返回客观结构化提炼报告。"""
    client = plugin._get_bili_client()
    ref = await plugin._run_in_pool(client.resolve_ref, bvid)
    if not ref.startswith("BV") and not ref.lower().startswith("av"):
        return "未识别到有效的 B 站视频标识。"

    umo = event.unified_msg_origin
    q_text = (question or "").strip() or extract_user_question(bvid, ref)
    job = ActiveJob(started=time.monotonic(), stage="工具处理中", bvid=ref)
    plugin._guard.active_jobs[umo] = job
    try:
        result = await plugin._orchestrator.process_video(
            job,
            ref,
            umo,
            question=q_text,
            budget=TimeBudget(started=job.started),
        )
        if result and result.digest and result.bundle is not None:
            plugin._session_store.put(
                umo,
                result.bundle,
                result.digest,
                frame_paths=list(result.images),
            )
            return f"视频《{result.bundle.meta.title}》的客观结构化提炼报告如下：\n{result.digest}"
        return "视频处理失败，可能网络或接口风控，请稍后再试。"
    except Exception as exc:
        logger.warning(f"{LOG} bilibili_watch 工具失败: {exc}")
        return f"看视频失败：{exc}"
    finally:
        plugin._guard.active_jobs.pop(umo, None)


async def tool_transcript(
    plugin: Any,
    event: Any,
    keyword: str = "",
    start: str = "",
    end: str = "",
    bvid: str = "",
    limit: int = 20,
) -> str:
    """`bilibili_transcript` 工具：检索本地字幕/ASR 原文缓存（支持 URL、多 P cid、find_any 兜底）。"""
    umo = event.unified_msg_origin
    raw_bvid = (bvid or "").strip()
    target = ""
    cid = 0
    resolved = ""
    requested_page = 0

    if raw_bvid:
        resolved = await plugin._run_in_pool(plugin._get_bili_client().resolve_ref, raw_bvid)
        requested_page = extract_page_number(resolved) or extract_page_number(raw_bvid)
        target = (resolved.split("?", 1)[0] if resolved else raw_bvid).strip()
    else:
        rec = plugin._session_store.get(umo)
        if rec:
            target = rec.bundle.meta.bvid
            cid = rec.bundle.meta.cid

    if not target:
        return "最近没有看过视频；先让我看一个视频，或直接提供 BV 号。"

    if not cid:
        if requested_page > 0:
            for rec in plugin._session_store.list_session_videos(umo):
                if (
                    rec.bundle.meta.bvid.upper() == target.upper()
                    and rec.bundle.meta.page == requested_page
                ):
                    cid = rec.bundle.meta.cid
                    break
        else:
            sess_rec = plugin._session_store.get(umo, target)
            if sess_rec:
                cid = sess_rec.bundle.meta.cid

    if not cid and requested_page > 0:
        try:
            meta = await plugin._run_in_pool(
                plugin._get_bili_client().get_video_meta, resolved or raw_bvid
            )
            if meta and meta.cid:
                target = meta.bvid
                cid = meta.cid
        except Exception as exc:
            logger.debug(f"{LOG} 按分 P 补查视频元信息失败(target={target}): {exc}")

    record = await plugin._run_in_pool(plugin._transcripts.get, target, cid)

    if record is None and cid == 0:
        record = await plugin._run_in_pool(plugin._transcripts.find_any, target)
        if record is not None and record.cid:
            cid = record.cid

    if record is None and cid == 0:
        try:
            meta = await plugin._run_in_pool(
                plugin._get_bili_client().get_video_meta, resolved or raw_bvid or target
            )
            if meta and meta.cid:
                target = meta.bvid
                cid = meta.cid
                record = await plugin._run_in_pool(plugin._transcripts.get, target, cid)
        except Exception as exc:
            logger.debug(f"{LOG} 按分 P 补查视频元信息失败(target={target}): {exc}")

    if record is None:
        return (
            f"没有 {target} 的原文缓存（可能过期，或该视频没有可用字幕/ASR）。"
            "可以重新让我看一次视频来生成缓存。"
        )
    if record.trust == "suspect":
        return (
            f"{target} 的字幕被判定为疑似错配，已不进入分析材料，因此不提供原文。"
            "建议配置 ASR 后重新观看，用音频转录替代。"
        )

    start_s = parse_time_point(start) if start else 0.0
    end_s = parse_time_point(end) if end else None
    if start and start_s is None:
        return "start 格式不对，请用秒数、mm:ss 或 hh:mm:ss。"
    if end and end_s is None:
        return "end 格式不对，请用秒数、mm:ss 或 hh:mm:ss。"

    search_cid = cid or int(getattr(record, "cid", 0) or 0)
    hits = await plugin._run_in_pool(
        plugin._transcripts.search,
        target,
        keyword,
        start_s or 0.0,
        end_s,
        max(1, min(int(limit or 20), 60)),
        search_cid,
    )
    if not hits:
        return "这个范围内没有匹配的原文；可以换关键词，或放宽时间范围。"

    source = {"official": "官方字幕", "ai": "B站AI字幕", "asr": "ASR转录"}.get(
        record.source, record.source
    )
    lines = [f"【{record.title or target}｜{source}｜共 {len(hits)} 条命中】"]
    for line in hits:
        lines.append(f"[{format_time_point(line.start)}] {line.text}")
    return "\n".join(lines)


def _pack_frame_tool_result(
    root_dir: Path,
    header_text: str,
    payloads: list[tuple[str, Path]],
    call_tool_result_cls: Any,
    image_content_cls: Any,
    text_content_cls: Any,
) -> Any:
    try:
        root = Path(root_dir).resolve()
        content = [text_content_cls(type="text", text=header_text)]
        for label, path in payloads:
            data_path = Path(path).resolve()
            if not data_path.is_relative_to(root):
                continue
            raw_b64 = base64.b64encode(data_path.read_bytes()).decode("ascii")
            mime = "image/png" if data_path.suffix.lower() == ".png" else "image/jpeg"
            content.append(text_content_cls(type="text", text=label))
            content.append(image_content_cls(type="image", data=raw_b64, mimeType=mime))
        return call_tool_result_cls(content=content)
    except Exception as exc:
        logger.warning(f"{LOG} 读取截图失败: {exc}")
        return call_tool_result_cls(
            content=[text_content_cls(type="text", text="读取截图失败，稍后再试。")]
        )


async def tool_frame(
    plugin: Any,
    event: Any,
    time_point: str,
    bvid: str = "",
    end_time: str = "",
    region: str = "auto",
    send_to_chat: bool = False,
) -> Any:
    """`bilibili_frame` 工具：按时间点/区间截帧，支持本地缓存命中、局部放大与直发聊天。"""
    try:
        from mcp.types import CallToolResult, ImageContent, TextContent
    except Exception:
        return "当前运行环境缺少 mcp.types，无法返回图片。"

    def text_result(text: str):
        return CallToolResult(content=[TextContent(type="text", text=text)])

    umo = event.unified_msg_origin
    wanted = (bvid or "").strip()
    wanted_bv = ""
    if wanted:
        ref = await plugin._run_in_pool(plugin._get_bili_client().resolve_ref, wanted)
        wanted_bv = (ref.split("?", 1)[0] if ref else wanted).strip()

    record = plugin._session_store.get(umo, wanted_bv)
    if record is None:
        if wanted:
            return text_result(f"当前会话近期未看过 {wanted}；请先看目标视频再截图。")
        return text_result("最近没有看过的视频；请先让我看一个视频再截图。")

    meta = record.bundle.meta
    target = parse_time_point(time_point)
    if target is None:
        return text_result("时间点格式不对，请用秒数、mm:ss 或 hh:mm:ss。")
    if meta.duration and target > meta.duration:
        return text_result(f"这个视频只有 {meta.duration} 秒，没有 {time_point} 这个时间点。")

    req_region = (region or "auto").strip().lower()
    if req_region == "auto":
        effective_region = "bottom" if getattr(record.bundle, "gameplay", False) else "none"
    elif req_region in VALID_FRAME_REGIONS:
        effective_region = req_region
    else:
        return text_result(
            "region 参数无效，可选：auto / none / bottom / top / center / left / right。"
        )

    client = plugin._get_bili_client()
    cache_key = f"{meta.bvid}_{meta.cid}"
    workdir = Path(plugin.data_dir) / "frames" / cache_key
    out_dir = workdir / "requested"

    # 区间连续抽帧模式
    if (end_time or "").strip():
        end_target = parse_time_point(end_time)
        if end_target is None:
            return text_result("end_time 格式不对，请用秒数、mm:ss 或 hh:mm:ss。")
        if meta.duration:
            end_target = min(end_target, float(meta.duration))
        span = abs(end_target - target)
        burst_count = max(2, min(6, int(round(span / 2.0)) + 1))
        try:
            info = await plugin._run_in_pool(
                client.get_stream_info, meta.bvid, meta.cid, purpose=StreamPurpose.FAST_720P
            )
            if not info or not info.ok:
                return text_result("这次没拿到视频流（可能网络/风控），稍后再试。")
            headers = client.media_headers()
            pairs = await plugin._run_in_pool(
                plugin._media_extractor.extract_frame_range,
                info.video_url,
                target,
                end_target,
                burst_count,
                out_dir,
                720,
                headers.get("Referer", "https://www.bilibili.com/"),
                headers.get("User-Agent", ""),
                headers.get("Cookie", ""),
            )
        except Exception as exc:
            logger.warning(f"{LOG} 区间连续截帧失败: {exc}")
            return text_result("这次没截到连续画面（可能网络/风控），稍后再试。")
        if not pairs:
            return text_result("这个时间段没有截到画面，稍后再试。")

        samples = [Sample(index=i + 1, time=ts, thumb=path) for i, (path, ts) in enumerate(pairs)]
        sheet_path = await plugin._run_in_pool(
            compose_contact_sheet,
            samples,
            out_dir / f"range_{int(min(target, end_target))}_{int(max(target, end_target))}.jpg",
        )
        payloads: list[tuple[str, Path]] = (
            [("区间连续画面联表", sheet_path)]
            if sheet_path is not None
            else [(f"第 {i} 帧（{format_time_point(ts)}）", p) for i, (p, ts) in enumerate(pairs, start=1)]
        )
        if send_to_chat:
            send_path = sheet_path or pairs[0][0]
            try:
                await event.send(MessageChain([Image.fromFileSystem(str(send_path))]))
            except Exception as exc:
                logger.warning(f"{LOG} 发送区间截图到聊天失败: {exc}")

        header_text = (
            f"{meta.bvid} 在 {format_time_point(min(target, end_target))}–"
            f"{format_time_point(max(target, end_target))} 连续截取了 {len(pairs)} 帧。"
        )
        return _pack_frame_tool_result(
            plugin.data_dir, header_text, payloads, CallToolResult, ImageContent, TextContent
        )

    # 单帧模式：不裁切且不发群时优先命中本地缓存
    frame_path: Path | None = None
    actual = target
    if effective_region == "none" and not send_to_chat:
        cached = await plugin._run_in_pool(find_cached_frame, workdir, target, 1.5)
        if cached is not None:
            frame_path, actual = cached

    if frame_path is None:
        try:
            info = await plugin._run_in_pool(
                client.get_stream_info, meta.bvid, meta.cid, purpose=StreamPurpose.SHARP_1080P30
            )
            if info and info.ok:
                headers = client.media_headers()
                pairs = await plugin._run_in_pool(
                    plugin._media_extractor.extract_frames,
                    info.video_url,
                    [target],
                    out_dir,
                    1080,
                    headers.get("Referer", "https://www.bilibili.com/"),
                    headers.get("User-Agent", ""),
                    headers.get("Cookie", ""),
                )
                if pairs:
                    frame_path, actual = pairs[0]
        except Exception as exc:
            logger.warning(f"{LOG} 按时间点截帧失败: {exc}")

    if frame_path is None:
        cached = await plugin._run_in_pool(find_cached_frame, workdir, target, 2.5)
        if cached is not None:
            frame_path, actual = cached

    if frame_path is None:
        return text_result("这个时间点没有截到画面（可能网络/风控），稍后再试。")

    if send_to_chat:
        try:
            await event.send(MessageChain([Image.fromFileSystem(str(frame_path))]))
        except Exception as exc:
            logger.warning(f"{LOG} 发送截图到聊天失败: {exc}")

    payloads = [("整帧画面", frame_path)]
    if effective_region != "none":
        cropped = await plugin._run_in_pool(crop_frame_region, frame_path, effective_region)
        if cropped is not None:
            label = (
                "底栏 UI 裁片（费用/技能卡/血条）"
                if effective_region == "bottom"
                else f"局部放大裁片（{effective_region}）"
            )
            payloads.append((label, cropped))

    header_text = (
        f"{meta.bvid} 在 {format_time_point(actual)} 附近的画面"
        f"（原片 {format_time_point(target)}）。"
    )
    return _pack_frame_tool_result(
        plugin.data_dir, header_text, payloads, CallToolResult, ImageContent, TextContent
    )


async def tool_up(plugin: Any, event: Any, query: str) -> str:
    """`bilibili_up` 工具：支持 UID、空间链接或 UP 主昵称检索主页与近期投稿。"""
    raw = str(query or "").strip()
    if not raw:
        return "请提供 UP 主的 UID、B 站空间链接或昵称关键词。"

    client = plugin._get_bili_client()
    normalized = normalize_up_query(raw)

    if normalized.isdigit():
        try:
            profile = await plugin._run_in_pool(fetch_up_profile, client, int(normalized))
            return format_up_profile(profile)
        except Exception as exc:
            logger.warning(f"{LOG} bilibili_up 查询 UID={normalized} 失败: {exc}")
            return f"查询 UID {normalized} 的主页信息失败，可能接口风控或用户不存在。"

    candidates = await plugin._run_in_pool(search_up_by_name, client, normalized, 5)
    if not candidates:
        return f"未找到昵称匹配「{normalized}」的 B 站 UP 主，可尝试更换关键词或直接提供 UID。"

    if len(candidates) == 1:
        uid = int(candidates[0].get("uid") or 0)
        if uid > 0:
            try:
                profile = await plugin._run_in_pool(fetch_up_profile, client, uid)
                return format_up_profile(profile)
            except Exception as exc:
                logger.warning(f"{LOG} bilibili_up 拉取唯一候选 UID={uid} 详情失败: {exc}")
                cand = candidates[0]
                return (
                    f"【UP 主：{cand.get('name', normalized)}】（UID: {uid}）\n"
                    f"• 粉丝数: {cand.get('fans', 0)} | 投稿数: {cand.get('videos', 0)}\n"
                    f"• 签名: {cand.get('sign') or '（无个性签名）'}"
                )

    return format_up_candidates(normalized, candidates, command_hint=False)


__all__ = [
    "VALID_FRAME_REGIONS",
    "format_up_profile",
    "format_up_candidates",
    "tool_watch",
    "tool_transcript",
    "tool_frame",
    "tool_up",
]
