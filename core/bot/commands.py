"""显式斜杠指令处理器（core.bot.commands）。

涵盖：/看视频 (bwatch)、/看帧 (bframe)、/看主页 (bup)、
/bili登录 (bili_login)、/bili注销 (bili_logout)、/bili状态 (bili_status)。
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

from astrbot.api import logger
from astrbot.api.message_components import Image, Plain
from astrbot.core.message.message_event_result import MessageChain

from core.bili.card import extract_bilibili_card_url
from core.bili.up import fetch_up_profile, normalize_up_query, search_up_by_name
from core.bot.tools import VALID_FRAME_REGIONS, format_up_candidates, format_up_profile
from core.bot.triggers import extract_user_question
from core.models import StreamPurpose
from core.utils.timecode import format_time_point, parse_time_point
from core.vision.cache import find_cached_frame
from core.vision.gameplay_hud import crop_frame_region

LOG = "[预知眼]"


async def handle_cmd_watch(plugin: Any, event: Any) -> str | None:
    """`/看视频` (`bwatch`)：仅在全部前置校验通过后才设置 `should_call_llm(True)`。"""
    umo = event.unified_msg_origin
    if umo in plugin._guard.active_jobs or umo in plugin._guard.pending_triggers:
        return "正在看视频中，请稍候片刻～"

    text = getattr(event, "message_str", "") or ""
    client = plugin._get_bili_client()
    ref = await plugin._run_in_pool(client.resolve_ref, text)
    if not ref.startswith("BV") and not ref.lower().startswith("av"):
        card_url = extract_bilibili_card_url(event)
        if card_url:
            ref = await plugin._run_in_pool(client.resolve_ref, card_url)

    if not ref.startswith("BV") and not ref.lower().startswith("av"):
        return "用法：/看视频 <B站链接或BV号> [可选提问]"

    if not plugin._guard.cooldown_ok(umo):
        return "操作太频繁啦，稍等几秒再看吧～"

    if not plugin._guard.quota_ok(event):
        return "今天的观看次数已用完啦！"

    question = extract_user_question(text, ref)
    plugin._guard.pending_triggers[umo] = {"ref": ref, "question": question}
    event.should_call_llm(True)
    return None


async def handle_cmd_frame(plugin: Any, event: Any) -> str | None:
    """`/看帧` (`bframe`)：截取当前会话最近视频的 1080P 单帧（可选局部放大）并直发聊天。"""
    umo = event.unified_msg_origin
    record = plugin._session_store.get(umo)
    if record is None:
        return "最近没有看过的视频；请先让我看一个视频再使用 /看帧。"

    text = getattr(event, "message_str", "") or ""
    tokens = text.strip().split()
    args = tokens[1:] if len(tokens) > 1 else []
    if not args:
        return "用法：/看帧 <时间点(如 02:30 或 90)> [top|bottom|center|left|right]"

    time_str = args[0]
    region = args[1].strip().lower() if len(args) >= 2 else "none"
    if region not in VALID_FRAME_REGIONS:
        return "区域参数无效，可选：top / bottom / center / left / right。"

    target = parse_time_point(time_str)
    if target is None:
        return "时间点格式不对，请用秒数、mm:ss 或 hh:mm:ss。"

    meta = record.bundle.meta
    if meta.duration and target > meta.duration:
        return f"这个视频只有 {meta.duration} 秒，没有 {time_str} 这个时间点。"

    workdir = Path(plugin.data_dir) / "frames" / f"{meta.bvid}_{meta.cid}"
    out_dir = workdir / "requested"
    frame_path: Path | None = None
    actual = target
    client = plugin._get_bili_client()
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
        logger.warning(f"{LOG} /看帧 抽帧失败: {exc}")

    if frame_path is None:
        cached = await plugin._run_in_pool(find_cached_frame, workdir, target, 2.5)
        if cached is not None:
            frame_path, actual = cached

    if frame_path is None:
        return "这次没截到图（可能网络/风控），稍后再试。"

    chain: list[Any] = [
        Plain(f"《{meta.title}》 {format_time_point(actual)} 画面："),
        Image.fromFileSystem(str(frame_path)),
    ]
    if region != "none":
        cropped = await plugin._run_in_pool(crop_frame_region, frame_path, region)
        if cropped is not None:
            chain.append(Plain(f"\n局部放大（{region}）："))
            chain.append(Image.fromFileSystem(str(cropped)))
    await event.send(MessageChain(chain))
    return None


async def handle_cmd_up(plugin: Any, event: Any) -> str:
    """`/看主页` (`bup`)：支持 UID、空间链接或昵称关键词检索 UP 主主页与近期投稿。"""
    text = getattr(event, "message_str", "") or ""
    parts = text.split(maxsplit=1)
    query = parts[1].strip() if len(parts) > 1 else ""
    if not query:
        return "用法：/看主页 <UID / 空间链接 / UP主昵称>"

    client = plugin._get_bili_client()
    normalized = normalize_up_query(query)

    if normalized.isdigit():
        try:
            profile = await plugin._run_in_pool(fetch_up_profile, client, int(normalized))
            return format_up_profile(profile)
        except Exception as exc:
            logger.warning(f"{LOG} 查询 UP 主页失败: {exc}")
            return "查询 UP 主页失败，可能接口风控或用户不存在。"

    candidates = await plugin._run_in_pool(search_up_by_name, client, normalized, 5)
    if not candidates:
        return f"未找到昵称匹配「{normalized}」的 UP 主，请输入精确 UID 或空间链接。"

    if len(candidates) == 1:
        uid = int(candidates[0].get("uid") or 0)
        if uid > 0:
            try:
                profile = await plugin._run_in_pool(fetch_up_profile, client, uid)
                return format_up_profile(profile)
            except Exception as exc:
                logger.warning(f"{LOG} 查询候选 UP 主页失败 uid={uid}: {exc}")
    return format_up_candidates(normalized, candidates, command_hint=True)


async def _poll_login_task(plugin: Any, event: Any, qrcode_key: str) -> None:
    """后台异步轮询二维码扫码状态，确认后存盘并失效旧客户端缓存。"""
    for _ in range(60):
        await asyncio.sleep(3)
        try:
            res = await plugin._run_in_pool(plugin._qr_service.poll_status, qrcode_key)
            if res.code == 0 and res.credentials:
                plugin._cred_manager.save(res.credentials)
                plugin._orchestrator.invalidate_client()
                client = plugin._get_bili_client()
                meta = await plugin._run_in_pool(
                    client.get_json, "https://api.bilibili.com/x/web-interface/nav"
                )
                uname = (meta.get("data") or {}).get("uname", "B站用户")
                uid = (meta.get("data") or {}).get("mid", "")
                await event.send(
                    MessageChain(
                        [Plain(f"🎉 扫码登录成功！\n已成功绑定账号：{uname} (UID: {uid})\n1080P 高画质已解锁！")]
                    )
                )
                return
            if res.code == 86038:
                await event.send(MessageChain([Plain("二维码已过期，请重新发送 /bili登录 申请。")]))
                return
        except Exception as exc:
            logger.warning(f"{LOG} 轮询登录异常: {exc}")
            break


async def handle_cmd_login(plugin: Any, event: Any) -> str | None:
    """`/bili登录` (`bili_login`)：[管理员] 申请登录二维码并启动后台轮询。"""
    if not plugin._guard.is_admin(event):
        return "只有管理员可以操作扫码登录哦～"

    try:
        session = await plugin._run_in_pool(
            plugin._qr_service.request_qrcode, Path(plugin.data_dir) / "qrcode"
        )
    except Exception as exc:
        return f"申请登录二维码失败：{exc}"

    msg_chain: list[Any] = [
        Plain("请使用【哔哩哔哩手机客户端】扫描下方二维码登录（180秒内有效）：\n")
    ]
    if session.qr_image_path:
        msg_chain.append(Image.fromFileSystem(str(session.qr_image_path)))
    else:
        msg_chain.append(Plain("（本地未安装 qrcode 库，无法渲染二维码图片）\n"))
    msg_chain.append(Plain(f"\n若图片无法显示，请直接在手机浏览器打开：\n{session.url}"))
    await event.send(MessageChain(msg_chain))

    asyncio.create_task(_poll_login_task(plugin, event, session.qrcode_key))
    return None


async def handle_cmd_logout(plugin: Any, event: Any) -> str:
    """`/bili注销` (`bili_logout`)：[管理员] 清除本地扫码凭据。"""
    if not plugin._guard.is_admin(event):
        return "只有管理员可以操作注销哦～"
    plugin._cred_manager.clear()
    plugin._orchestrator.invalidate_client()
    return "已成功注销并清除本地凭证，系统已自动回退到游客态或默认配置。"


async def handle_cmd_status(plugin: Any, event: Any) -> str:
    """`/bili状态` (`bili_status`)：查看登录态、Cookie 刷新建议、ASR、FFmpeg 与功能开关。"""
    has_qr_cred = plugin._cred_manager.has_valid_credential()
    sessdata = plugin._cred_manager.get_sessdata() or plugin.cfg.sessdata
    asr_prov = plugin.cfg.asr_provider

    status_text = "未登录 (游客态 360P/480P)"
    cookie_hint = "未登录（无需检查）"
    if has_qr_cred:
        status_text = "已登录 [扫码凭据，解锁 1080P 高清]"
    elif sessdata:
        status_text = "已登录 [来自独立配置/环境变量，解锁 1080P 高清]"

    if sessdata:
        try:
            client = plugin._get_bili_client()
            refresh_info = await plugin._run_in_pool(client.check_cookie_refresh)
            if refresh_info.get("ok"):
                cookie_hint = (
                    "建议重新扫码刷新（发送 /bili登录）"
                    if refresh_info.get("refresh")
                    else "有效（无需刷新）"
                )
            else:
                cookie_hint = "状态未知（凭据可能已失效，可尝试 /bili登录 重新绑定）"
        except Exception as exc:
            logger.debug(f"{LOG} 状态页检测 Cookie 刷新失败: {exc}")
            cookie_hint = "检测跳过（网络暂不可达）"

    style_labels = {
        "tool": "客观结构化报告 (tool)",
        "persona": "跟随主模型人设 (persona)",
        "brief": "极简要点速览 (brief)",
    }
    style_text = style_labels.get(plugin.cfg.delivery_style, plugin.cfg.delivery_style)
    hybrid_text = "已启用" if plugin.cfg.hybrid_visual_enabled else "已关闭"

    lines = [
        f"【逐渐完善的预知眼 v{getattr(plugin, 'version', '2.0.0')} 系统状态】",
        f"• 登录状态: {status_text}",
        f"• 凭据体检: {cookie_hint}",
        f"• ASR 语音识别: {asr_prov.upper() if asr_prov != 'none' else '已禁用'}",
        f"• 交付风格: {style_text}",
        f"• 图文混合看图: {hybrid_text}",
        f"• FFmpeg 状态: {plugin._media_extractor.get_ffmpeg_exe()}",
    ]
    return "\n".join(lines)


__all__ = [
    "handle_cmd_watch",
    "handle_cmd_frame",
    "handle_cmd_up",
    "handle_cmd_login",
    "handle_cmd_logout",
    "handle_cmd_status",
]
