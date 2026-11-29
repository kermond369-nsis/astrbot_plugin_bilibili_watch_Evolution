"""自然语言触发、等待安抚与主模型上下文注入钩子（core.bot.triggers）。"""

from __future__ import annotations

import re
import time
from pathlib import Path
from typing import Any

from astrbot.api import logger
from astrbot.api.message_components import Image, Plain
from astrbot.core.agent.message import TextPart
from astrbot.core.message.message_event_result import MessageChain

from core.bili.card import extract_bilibili_card_url
from core.engine.guard import ActiveJob
from core.models import TimeBudget
from core.profiles.prompts import build_delivery_instruction

LOG = "[预知眼]"

_CMD_PREFIX_RE = re.compile(
    r"^\s*/?(?:看视频(?=\s|https?://|BV|av|$)|bwatch(?=\s|https?://|BV|av|$))\s*",
    re.IGNORECASE,
)
_URL_STRIP_RE = re.compile(r"https?://\S+", re.IGNORECASE)
_ID_STRIP_RE = re.compile(
    r"(?:BV[0-9A-Za-z]{10}|(?<![0-9A-Za-z_])av\d+)(?:\?(?:p|page)=\d+)?",
    re.IGNORECASE,
)
_WAIT_WHITELIST_PREFIXES = ("stop", "reset", "new", "help")


def extract_user_question(text: str, ref: str = "") -> str:
    """从用户消息中剥离命令前缀、URL、BV/av 号后提取有效提问文本。"""
    raw = (text or "").strip()
    if not raw:
        return ""
    cleaned = _CMD_PREFIX_RE.sub("", raw)
    cleaned = _URL_STRIP_RE.sub(" ", cleaned)
    cleaned = _ID_STRIP_RE.sub(" ", cleaned)
    if ref:
        base_ref = ref.split("?", 1)[0].strip()
        cleaned = re.sub(re.escape(ref), " ", cleaned, flags=re.IGNORECASE)
        if base_ref:
            cleaned = re.sub(re.escape(base_ref), " ", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" \t\r\n,，.。:：;；-—|/")
    meaningful = re.sub(r"[\s\W_]+", "", cleaned)
    if len(cleaned) < 2 or len(meaningful) < 2:
        return ""
    return cleaned[:300]


def inject_temp_context(req: Any, text: str) -> bool:
    """将文本作为仅本次请求可见的临时附加用户内容注入；不支持时返回 False 供调用方回退。"""
    parts = getattr(req, "extra_user_content_parts", None)
    if parts is None:
        return False
    try:
        part = TextPart(text=text)
        if hasattr(part, "mark_as_temp"):
            part = part.mark_as_temp()
        parts.append(part)
        return True
    except Exception as exc:
        logger.warning(f"{LOG} 注入临时上下文失败，回退为 prompt 方式: {exc}")
        return False


def suppress_watch_tool(req: Any) -> None:
    """从本次 Provider 请求的工具集中移除 bilibili_watch，防止同一视频被重复抓取。"""
    tools = getattr(req, "func_tool", None)
    try:
        if tools is not None and hasattr(tools, "remove_tool"):
            tools.remove_tool("bilibili_watch")
            return
        if isinstance(tools, list):
            tools[:] = [t for t in tools if getattr(t, "name", "") != "bilibili_watch"]
    except Exception as exc:
        logger.warning(f"{LOG} 移除重复 llm tool 失败(不影响主流程): {exc}")


async def handle_waiting_notice(plugin: Any, event: Any) -> None:
    """安抚状态拦截：看片过程中群友若催促，发送已耗时与当前阶段并放行核心系统指令。"""
    if not getattr(plugin.cfg, "wait_notice_enabled", True):
        return
    if not getattr(event, "is_at_or_wake_command", False):
        return

    umo = event.unified_msg_origin
    job = plugin._guard.active_jobs.get(umo)
    if not job:
        return

    text = getattr(event, "message_str", "") or ""
    normalized = text.strip().lstrip("/").lower()
    if any(normalized.startswith(cmd) for cmd in _WAIT_WHITELIST_PREFIXES):
        return

    elapsed = max(0, int(time.monotonic() - job.started))
    await event.send(
        MessageChain([Plain(f"还在看呢…已经看了 {elapsed} 秒（当前阶段：{job.stage}），别催啦～")])
    )
    event.stop_event()


async def handle_message_detect(plugin: Any, event: Any) -> None:
    """自然语言触发：@bot 含 B 站链接或小程序卡片时先解析链接，再校验冷却与配额并登记任务。"""
    if not getattr(event, "is_at_or_wake_command", False):
        return

    text = getattr(event, "message_str", "") or ""
    if plugin._guard.is_plugin_command(text):
        return

    umo = event.unified_msg_origin
    if umo in plugin._guard.active_jobs or umo in plugin._guard.pending_triggers:
        return

    client = plugin._get_bili_client()
    ref = await plugin._run_in_pool(client.resolve_ref, text)
    if not ref.startswith("BV") and not ref.lower().startswith("av"):
        card_url = extract_bilibili_card_url(event)
        if card_url:
            ref = await plugin._run_in_pool(client.resolve_ref, card_url)
            logger.info(f"{LOG} 成功从小程序卡片/引用链提取到 B 站链接: {card_url}")

    if not ref.startswith("BV") and not ref.lower().startswith("av"):
        return

    if not plugin._guard.cooldown_ok(umo):
        return

    if not plugin._guard.quota_ok(event):
        await event.send(MessageChain([Plain("今天看视频的次数用完啦，明天再来找我吧！")]))
        event.stop_event()
        return

    question = extract_user_question(text, ref)
    plugin._guard.pending_triggers[umo] = {"ref": ref, "question": question}


def _pick_keyframe_image(images: list[str]) -> str | None:
    if not images:
        return None
    for path in images:
        name = Path(path).name.lower()
        if not name.startswith(("hud_", "dual_hud_", "comment_board")):
            return path
    return images[0]


def _event_has_reply(event: Any) -> bool:
    """检测消息是否包含引用/回复组件（用于自动识别对机器人视频总结的引用追问）。"""
    msg_obj = getattr(event, "message_obj", None)
    chain = getattr(msg_obj, "message", None)
    if isinstance(chain, (list, tuple)):
        for seg in chain:
            cls_name = type(seg).__name__.lower()
            seg_type = str(getattr(seg, "type", "") or "").lower()
            if cls_name == "reply" or seg_type == "reply":
                return True
    raw = getattr(event, "raw_message", None)
    if isinstance(raw, dict):
        raw_segs = raw.get("message")
        if isinstance(raw_segs, list):
            for seg in raw_segs:
                if isinstance(seg, dict) and str(seg.get("type", "")).lower() == "reply":
                    return True
    return False


async def handle_llm_request(plugin: Any, event: Any, req: Any) -> None:
    """主模型请求前钩子：执行待处理视频分析，或注入多视频追问/对比上下文。"""
    umo = event.unified_msg_origin
    pending = plugin._guard.pending_triggers.pop(umo, None)

    if not pending:
        user_msg = getattr(event, "message_str", "") or ""
        has_reply = _event_has_reply(event)
        if plugin._session_store.is_followup_message(umo, user_msg, has_reply=has_reply):
            followup_prompt = plugin._session_store.build_followup_prompt(umo, user_msg)
            if followup_prompt:
                if not inject_temp_context(req, followup_prompt):
                    req.prompt = followup_prompt + ("\n\n" + (req.prompt or ""))
                logger.info(f"{LOG} 成功注入会话追问/对比记忆 (reply={has_reply})")
        return

    ref = str(pending.get("ref") or "")
    question = str(pending.get("question") or "")
    job = ActiveJob(started=time.monotonic(), stage="拉取数据", bvid=ref)
    plugin._guard.active_jobs[umo] = job

    if getattr(plugin.cfg, "ack_enabled", True):
        ack_msg = getattr(plugin.cfg, "ack_template", "") or "收到链接，正在为你解析视频内容，请稍候..."
        try:
            await event.send(MessageChain([Plain(ack_msg)]))
        except Exception as exc:
            logger.debug(f"{LOG} 发送观看回执失败(不影响主流程): {exc}")

    try:
        result = await plugin._orchestrator.process_video(
            job,
            ref,
            umo,
            question=question,
            budget=TimeBudget(started=job.started),
        )
        digest = getattr(result, "digest", "") or ""
        bundle = getattr(result, "bundle", None)
        images = list(getattr(result, "images", None) or [])

        if digest and bundle is not None:
            plugin._session_store.put(umo, bundle, digest, frame_paths=images)
            has_uncertain = any(token in digest for token in ("不可辨识", "不确定", "不可读"))
            report = build_delivery_instruction(
                plugin.cfg.delivery_style,
                bundle.meta.title,
                digest,
                question=question,
                has_uncertain=has_uncertain,
                has_frames=bool(images),
                has_transcript=bool(bundle.subtitles),
            )
            if not inject_temp_context(req, report):
                req.prompt = report
            suppress_watch_tool(req)

            if getattr(plugin.cfg, "send_keyframe_image", False) and images:
                scene_img = _pick_keyframe_image(images)
                if scene_img:
                    try:
                        await event.send(MessageChain([Image.fromFileSystem(scene_img)]))
                    except Exception as exc:
                        logger.warning(f"{LOG} 自动附带关键帧图失败(不影响主流程): {exc}")
        else:
            note = "（视频内容获取失败，可能触发网络或接口风控，请简要客观地向用户说明）"
            if not inject_temp_context(req, note):
                req.prompt = note
    except Exception as exc:
        logger.error(f"{LOG} 视频全流程处理异常: {exc}", exc_info=True)
        note = "（这次获取内容遇到了点小问题，请稍后再试）"
        if not inject_temp_context(req, note):
            req.prompt = note + "\n" + (req.prompt or "")
    finally:
        plugin._guard.active_jobs.pop(umo, None)


__all__ = [
    "extract_user_question",
    "inject_temp_context",
    "suppress_watch_tool",
    "handle_waiting_notice",
    "handle_message_detect",
    "handle_llm_request",
]
