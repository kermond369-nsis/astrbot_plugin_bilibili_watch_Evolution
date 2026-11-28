"""astrbot_plugin_bilibili_watch

智能清洗与双模门控的 B 站多模态感知插件。
子代理（眼睛）在隔离上下文提炼客观事实，主模型（脑子）以自身人设与语气自然发声。
"""

from __future__ import annotations

import asyncio
import base64
import functools
import re
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path

PLUGIN_DIR = Path(__file__).resolve().parent
if str(PLUGIN_DIR) not in sys.path:
    sys.path.insert(0, str(PLUGIN_DIR))

# 热重载模块刷新，防止旧字节码残留
for mod_name in list(sys.modules.keys()):
    if mod_name.startswith("core.") or mod_name == "core":
        sys.modules.pop(mod_name, None)

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.message_components import Image, Plain
from astrbot.api.star import Context, Star
from astrbot.core.agent.message import TextPart
from astrbot.core.message.message_event_result import MessageChain
from astrbot.core.utils.astrbot_path import get_astrbot_plugin_data_path

from core.auth.credential_manager import CredentialManager
from core.auth.qr_login import BiliQrLoginService

from core.asr.engine_mimo import MimoASREngine
from core.asr.engine_openai_compatible import OpenAICompatibleASREngine
from core.cleaner.asr_cleaner import (
    convert_asr_segments_to_subtitles,
    convert_asr_text_to_subtitles,
)
from core.cleaner.pipeline import run_clean_pipeline
from core.client.bili_client import BiliClient, extract_page_number
from core.client.card_extractor import extract_bilibili_card_url
from core.client.media_extractor import MediaExtractor
from core.client.up_extractor import fetch_up_profile, normalize_up_query
from core.config import AppConfig
from core.gating.router import GatingRouter
from core.media.frame_plan import hud_interval, plan_frame_count, select_scene_times
from core.media.sampler import (
    Sample,
    analyze_changes,
    cleanup_old_frames,
    compose_contact_sheet,
    compose_hud_sheet,
    crop_frame_region,
    crop_hud_frame,
    find_cached_frame,
    sample_stream,
    sample_videoshot,
)
from core.models import (
    CleanedVideoBundle,
    GatingPlan,
    ProcessingMode,
    RawSubtitleItem,
    SubtitleTrack,
)
from core.perception.evidence import assess_subtitle_trust, is_gameplay
from core.perception.prompt_builder import (
    EvidenceBundle,
    SheetInfo,
    build_analysis_input,
    build_delivery_instruction,
    fallback_image_indices,
    pick_system_prompt,
)
from core.perception.session_store import SessionStore
from core.perception.transcript_store import (
    TranscriptLine,
    TranscriptRecord,
    TranscriptStore,
)
from core.utils.timecode import format_time_point, parse_time_point
from core.web.api import PluginWebAPI

PLUGIN_NAME = "astrbot_plugin_bilibili_watch"
PLUGIN_VERSION = "1.2.0"  # 与 metadata.yaml 保持一致
LOG = "[预知眼]"

_SLASH_COMMAND_PREFIXES = (
    "/看视频",
    "/bwatch",
    "/看主页",
    "/bup",
    "/看帧",
    "/bframe",
    "/bili",
)
_PLUGIN_COMMAND_NAMES = frozenset(
    {
        "看视频",
        "bwatch",
        "看主页",
        "bup",
        "看帧",
        "bframe",
        "bili登录",
        "bili_login",
        "bili注销",
        "bili_logout",
        "bili状态",
        "bili_status",
    }
)
_CMD_PREFIX_RE = re.compile(
    r"^\s*/?(?:看视频(?=\s|https?://|BV|av|$)|bwatch\b)\s*",
    re.IGNORECASE,
)
_URL_STRIP_RE = re.compile(r"https?://\S+", re.IGNORECASE)
_ID_STRIP_RE = re.compile(
    r"(?:BV[0-9A-Za-z]{10}|(?<![0-9A-Za-z_])av\d+)(?:\?(?:p|page)=\d+)?",
    re.IGNORECASE,
)
_VALID_FRAME_REGIONS = ("none", "bottom", "top", "center", "left", "right")

# 运行时数据统一放在 AstrBot 标准插件数据目录：data/plugin_data/<插件名>
# （凭据、ASR 缓存音频、关键帧截图都写到这里，便于用户备份/迁移/审计）
PLUGIN_DATA_DIR = Path(get_astrbot_plugin_data_path()) / PLUGIN_NAME


@dataclass
class ActiveJob:
    started: float
    stage: str
    bvid: str = ""
    title: str = ""


class BilibiliWatchPlugin(Star):
    def __init__(self, context: Context, config=None):
        super().__init__(context)
        # 保留 AstrBot 的配置对象（dict 子类，带 save_config_async），设置页保存时用
        self._plugin_config = config if isinstance(config, dict) else None
        # 统一分层配置读取：WebUI 传入 > 本地 config.json > 环境变量
        self.cfg = AppConfig.load(PLUGIN_DIR, config)
        PLUGIN_DATA_DIR.mkdir(parents=True, exist_ok=True)
        self._cred_manager = CredentialManager(PLUGIN_DATA_DIR)
        self._qr_service = BiliQrLoginService()
        self._session_store = SessionStore(ttl_seconds=1800)
        self._transcripts = TranscriptStore(
            PLUGIN_DATA_DIR / "transcripts", ttl_hours=self.cfg.transcript_ttl_hours
        )
        self._active_jobs: dict[str, ActiveJob] = {}
        self._pending_triggers: dict[str, dict] = {}
        self._cooldown: dict[str, float] = {}
        self._user_quota: dict[str, tuple[str, int]] = {}
        self._bili_client: BiliClient | None = None
        self._bili_client_sig: tuple[str, str, str] | None = None
        self._video_cache: dict[str, tuple[float, str, CleanedVideoBundle, list[str]]] = {}
        self._inflight: dict[str, asyncio.Future] = {}

        # 独立线程池，完全不阻塞 AstrBot 事件循环
        self._executor = ThreadPoolExecutor(max_workers=4, thread_name_prefix="bili-watch")
        self._semaphore = asyncio.Semaphore(2)

        # 核心服务组件
        self._media_extractor = MediaExtractor(self.cfg.ffmpeg_path)
        self._router = GatingRouter()

        # 可视化设置页（views/settings + register_web_api）
        self._web_api = PluginWebAPI(
            self,
            plugin_root=PLUGIN_DIR,
            data_dir=PLUGIN_DATA_DIR,
            plugin_name=PLUGIN_NAME,
            version=PLUGIN_VERSION,
        )
        self._web_api.register(context)

        logger.info(f"{LOG} 插件已加载 (版本 {PLUGIN_VERSION}，智能清洗与三模门控模式)")

    async def terminate(self) -> None:
        try:
            self._executor.shutdown(wait=False, cancel_futures=True)
        except Exception:
            pass
        self._active_jobs.clear()
        self._pending_triggers.clear()
        self._video_cache.clear()
        self._inflight.clear()
        logger.info(f"{LOG} 插件已卸载")

    # -- 辅助工具 -----------------------------------------------------

    async def _run_in_pool(self, func, *args, **kwargs):
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(
            self._executor, functools.partial(func, *args, **kwargs)
        )

    @staticmethod
    def _cache_key(meta) -> str:
        """多 P 隔离键：{bvid}_{cid}。"""
        return f"{meta.bvid}_{meta.cid}"

    @staticmethod
    def _flight_key(
        bvid: str,
        cid: int,
        question: str,
        gameplay_mode: str,
        hybrid_enabled: bool,
    ) -> str:
        q_norm = re.sub(r"\s+", " ", (question or "").strip()).lower()
        return (
            f"{(bvid or '').upper()}|{int(cid or 0)}|{q_norm}|"
            f"{(gameplay_mode or 'auto').strip().lower()}|{int(bool(hybrid_enabled))}"
        )

    @staticmethod
    def _extract_user_question(text: str, ref: str = "") -> str:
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

    def _get_bili_client(self) -> BiliClient:
        """复用线程安全的 BiliClient，仅在登录凭据变更时重建。"""
        sessdata = self._cred_manager.get_sessdata() or self.cfg.sessdata
        bili_jct = self._cred_manager.get_bili_jct()
        dedeuserid = self._cred_manager.get_dedeuserid()
        sig = (sessdata, bili_jct, dedeuserid)
        if self._bili_client is not None and self._bili_client_sig == sig:
            return self._bili_client
        extra = {
            k: v
            for k, v in self._cred_manager.as_cookie_dict().items()
            if k != "SESSDATA"
        }
        self._bili_client = BiliClient(
            sessdata=sessdata,
            extra_cookies=extra or None,
        )
        self._bili_client_sig = sig
        return self._bili_client

    def _get_asr_engine(self):
        provider = self.cfg.asr_provider.lower()
        if provider == "mimo":
            key = self.cfg.mimo_api_key
            return MimoASREngine(api_key=key, base_url=self.cfg.mimo_base_url) if key else None
        elif provider == "siliconflow":
            key = self.cfg.siliconflow_api_key
            return (
                OpenAICompatibleASREngine(
                    api_key=key,
                    base_url=self.cfg.siliconflow_base_url,
                    model=self.cfg.siliconflow_model,
                )
                if key
                else None
            )
        return None

    # -- 权限与流控 ---------------------------------------------------

    def _quota_ok(self, event: AstrMessageEvent) -> bool:
        quota = self.cfg.user_daily_quota
        if quota <= 0:
            return True
        sender = str(event.get_sender_id() or "")
        if not sender:
            return True
        if self.cfg.quota_exempt_admins:
            is_admin = getattr(event, "is_admin", False)
            if is_admin() if callable(is_admin) else is_admin:
                return True
        today = time.strftime("%Y-%m-%d")
        key = f"{today}|{sender}"
        used = self._user_quota.get(key, (today, 0))[1]
        if used >= quota:
            return False
        self._user_quota[key] = (today, used + 1)
        return True

    def _cooldown_ok(self, umo: str) -> bool:
        cd = self.cfg.cooldown_seconds
        now = time.monotonic()
        if now - self._cooldown.get(umo, 0) < cd:
            return False
        self._cooldown[umo] = now
        return True

    # -- 触发与等待安抚 -----------------------------------------------

    @filter.event_message_type(filter.EventMessageType.ALL, priority=1001)
    async def on_waiting_notice(self, event: AstrMessageEvent):
        """安抚状态拦截：看片过程中群友若催促，发送耗时安抚，同时放行核心指令。"""
        if not self.cfg.wait_notice_enabled:
            return
        if not getattr(event, "is_at_or_wake_command", False):
            return
        umo = event.unified_msg_origin
        job = self._active_jobs.get(umo)
        if not job:
            return

        text = getattr(event, "message_str", "") or ""
        # 白名单核心系统指令放行
        if any(text.strip().lstrip("/").lower().startswith(c) for c in ("stop", "reset", "new", "help")):
            return

        elapsed = int(time.monotonic() - job.started)
        await event.send(
            MessageChain([Plain(f"还在看呢…已经看了 {elapsed} 秒（当前阶段：{job.stage}），别催啦～")])
        )
        event.stop_event()

    @filter.event_message_type(filter.EventMessageType.ALL, priority=1000)
    async def on_message_detect(self, event: AstrMessageEvent):
        """自然语言触发：@bot 带有 B 站链接时登记任务。"""
        if not getattr(event, "is_at_or_wake_command", False):
            return
        text = getattr(event, "message_str", "") or ""
        stripped_lower = text.strip().lower()
        first_token = stripped_lower.split()[0].lstrip("/") if stripped_lower else ""
        # 放行显式指令（含无前导斜杠的 @bot 看视频 BV1...），避免与 cmd_watch 等重复触发或重复扣配额
        if any(stripped_lower.startswith(cmd) for cmd in _SLASH_COMMAND_PREFIXES) or (
            first_token in _PLUGIN_COMMAND_NAMES
        ):
            return

        umo = event.unified_msg_origin
        if umo in self._active_jobs or umo in self._pending_triggers:
            return

        client = self._get_bili_client()
        # 先确认存在有效 B 站链接/卡片，再触发冷却与配额校验
        ref = await self._run_in_pool(client.resolve_ref, text)
        if not ref.startswith("BV") and not ref.lower().startswith("av"):
            card_url = extract_bilibili_card_url(event)
            if card_url:
                ref = await self._run_in_pool(client.resolve_ref, card_url)
                logger.info(f"{LOG} 成功从小程序卡片/引用链提取到 B 站链接: {card_url}")

        if not ref.startswith("BV") and not ref.lower().startswith("av"):
            return

        if not self._cooldown_ok(umo):
            return

        if not self._quota_ok(event):
            await event.send(MessageChain([Plain("今天看视频的次数用完啦，明天再来找我吧！")]))
            event.stop_event()
            return

        question = self._extract_user_question(text, ref)
        self._pending_triggers[umo] = {"ref": ref, "question": question}

    # -- 核心处理与主模型注入 -----------------------------------------

    @filter.on_llm_request(priority=900)
    async def on_llm_request_hook(self, event: AstrMessageEvent, req):
        """在主模型发起回复前，处理视频并将提炼事实注入 req.prompt。"""
        umo = event.unified_msg_origin
        pending = self._pending_triggers.pop(umo, None)

        # 检查是否为对上一视频的追问
        if not pending:
            user_msg = getattr(event, "message_str", "") or ""
            if self._session_store.is_followup_message(umo, user_msg):
                followup_prompt = self._session_store.build_followup_prompt(umo, user_msg)
                if followup_prompt:
                    if not self._inject_temp_context(req, followup_prompt):
                        req.prompt = followup_prompt + ("\n\n" + (req.prompt or ""))
                    logger.info(f"{LOG} 成功注入 30 分钟会话追问记忆")
            return

        # 开始处理新视频
        ref = pending["ref"]
        question = str(pending.get("question") or "")
        job = ActiveJob(started=time.monotonic(), stage="拉取数据", bvid=ref)
        self._active_jobs[umo] = job

        # 发送先行回执 (ACK)
        if self.cfg.ack_enabled:
            ack_msg = self.cfg.ack_template
            try:
                await event.send(MessageChain([Plain(ack_msg)]))
            except Exception:
                pass

        try:
            digest, bundle, images = await self._process_video_pipeline(
                job, ref, event, question=question
            )

            if digest and bundle:
                # 存入 30 分钟会话记忆 (供后续精准追问与跨视频对比使用)
                self._session_store.put(umo, bundle, digest, frame_paths=images)
                has_uncertain = any(
                    token in digest for token in ("不可辨识", "不确定", "不可读")
                )
                report = build_delivery_instruction(
                    self.cfg.delivery_style,
                    bundle.meta.title,
                    digest,
                    question=question,
                    has_uncertain=has_uncertain,
                    has_frames=bool(images),
                    has_transcript=bool(bundle.subtitles),
                )
                if not self._inject_temp_context(req, report):
                    req.prompt = report
                # 本次请求已把视频看完了，摘掉工具避免主模型重复抓一遍
                self._suppress_watch_tool(req)

                if self.cfg.send_keyframe_image and images:
                    scene_img = next(
                        (p for p in images if not Path(p).name.startswith("hud_")),
                        images[0],
                    )
                    try:
                        await event.send(MessageChain([Image.fromFileSystem(scene_img)]))
                    except Exception as exc:
                        logger.warning(f"{LOG} 自动附带关键帧图失败(不影响主流程): {exc}")
            else:
                note = "（视频内容获取失败，可能触发网络或接口风控，请简要客观地向用户说明）"
                if not self._inject_temp_context(req, note):
                    req.prompt = note
        except Exception as exc:
            logger.error(f"{LOG} 视频全流程处理异常: {exc}", exc_info=True)
            note = "（这次获取内容遇到了点小问题，请稍后再试）"
            if not self._inject_temp_context(req, note):
                req.prompt = note + "\n" + (req.prompt or "")
        finally:
            self._active_jobs.pop(umo, None)

    @staticmethod
    def _inject_temp_context(req, text: str) -> bool:
        """把文本作为「仅本次请求可见」的附加用户内容注入。

        AstrBot 4.x 推荐用 `req.extra_user_content_parts` + `mark_as_temp()` 追加，
        既保留用户原始发言，也不会写进会话历史；旧版本不支持时返回 False，
        由调用方回退到修改 `req.prompt`。
        """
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

    @staticmethod
    def _suppress_watch_tool(req) -> None:
        """从本次 Provider 请求的工具集中移除 bilibili_watch，防止同一视频被处理两次。"""
        tools = getattr(req, "func_tool", None)
        try:
            if tools is not None and hasattr(tools, "remove_tool"):
                tools.remove_tool("bilibili_watch")
                return
            if isinstance(tools, list):
                tools[:] = [t for t in tools if getattr(t, "name", "") != "bilibili_watch"]
        except Exception as exc:
            logger.warning(f"{LOG} 移除重复 llm tool 失败(不影响主流程): {exc}")

    def _prune_video_cache(self, ttl_sec: int) -> None:
        now = time.monotonic()
        if ttl_sec <= 0:
            self._video_cache.clear()
            return
        expired = [k for k, v in self._video_cache.items() if now - v[0] > ttl_sec]
        for key in expired:
            self._video_cache.pop(key, None)
        if len(self._video_cache) > 50:
            oldest = sorted(self._video_cache.items(), key=lambda kv: kv[1][0])
            for key, _ in oldest[: len(self._video_cache) - 50]:
                self._video_cache.pop(key, None)

    async def _process_video_pipeline(
        self,
        job: ActiveJob,
        ref: str,
        event: AstrMessageEvent,
        question: str = "",
    ) -> tuple[str, CleanedVideoBundle, list[str]]:
        """端到端核心处理流水线（含视频级缓存与 Single-Flight 并发合并）。"""
        client = self._get_bili_client()

        # 1. 抓取元数据（含分区、标签、封面、分P列表）
        job.stage = "抓取视频详情"
        meta = await self._run_in_pool(client.get_video_meta, ref)
        job.bvid = meta.bvid
        job.title = meta.title

        flight_key = self._flight_key(
            meta.bvid,
            meta.cid,
            question,
            self.cfg.gameplay_mode,
            self.cfg.hybrid_visual_enabled,
        )
        ttl_sec = max(0, int(self.cfg.video_cache_ttl_minutes or 0)) * 60
        self._prune_video_cache(ttl_sec)
        if ttl_sec > 0:
            cached = self._video_cache.get(flight_key)
            if cached is not None and time.monotonic() - cached[0] <= ttl_sec:
                _, cached_digest, cached_bundle, cached_images = cached
                logger.info(f"{LOG} 命中视频级缓存 ({meta.bvid} cid={meta.cid})")
                return cached_digest, cached_bundle, list(cached_images)

        existing = self._inflight.get(flight_key)
        if existing is not None:
            job.stage = "等待同视频并发任务"
            logger.info(f"{LOG} Single-Flight 合并并发请求 ({flight_key})")
            digest, bundle, images = await asyncio.shield(existing)
            return digest, bundle, list(images)

        loop = asyncio.get_running_loop()
        future: asyncio.Future = loop.create_future()
        self._inflight[flight_key] = future

        def _consume_exception(fut: asyncio.Future) -> None:
            if not fut.cancelled():
                try:
                    fut.exception()
                except Exception:
                    pass

        future.add_done_callback(_consume_exception)

        try:
            async with self._semaphore:
                result = await self._execute_video_pipeline(
                    job, client, meta, event, question=question
                )
            digest, bundle, images = result
            if ttl_sec > 0 and digest and not digest.startswith("（"):
                self._video_cache[flight_key] = (
                    time.monotonic(),
                    digest,
                    bundle,
                    list(images),
                )
                self._prune_video_cache(ttl_sec)
            if not future.done():
                future.set_result((digest, bundle, list(images)))
            return digest, bundle, list(images)
        except asyncio.CancelledError:
            if not future.done():
                future.cancel()
            raise
        except BaseException as exc:
            if not future.done():
                future.set_exception(exc)
            raise
        finally:
            if not future.done():
                future.cancel()
            if self._inflight.get(flight_key) is future:
                self._inflight.pop(flight_key, None)

    async def _execute_video_pipeline(
        self,
        job: ActiveJob,
        client: BiliClient,
        meta,
        event: AstrMessageEvent,
        question: str = "",
    ) -> tuple[str, CleanedVideoBundle, list[str]]:
        """真正执行视频抓取 -> 字幕校验/ASR -> 智能清洗 -> 门控 -> 画面证据 -> 子代理提炼。"""
        # 2. 并发抓取弹幕、评论、字幕+官方章节、高能进度条曲线
        job.stage = "抓取弹幕/评论/字幕/高能曲线"
        danmaku_list, comments, player_extras, pbp_data = await asyncio.gather(
            self._run_in_pool(client.get_danmaku, meta.cid),
            self._run_in_pool(client.get_comments, meta.aid, 40),
            self._run_in_pool(client.get_player_extras, meta.bvid, meta.cid),
            self._run_in_pool(client.get_pbp, meta.cid),
        )
        track, view_points = player_extras

        # 3. 字幕可信度预检：优先复用本地非可疑原文缓存，否则尝试 ASR 重建口播
        stream_info = None
        prefetched_evidence = None
        trust = assess_subtitle_trust(track, meta, comments)
        extra_text = " ".join(c.content for c in comments[:10])[:800]
        if (not track.items) or trust.level == "suspect":
            cached_transcript = await self._run_in_pool(
                self._transcripts.get, meta.bvid, meta.cid
            )
            if (
                cached_transcript is not None
                and cached_transcript.trust != "suspect"
                and cached_transcript.lines
            ):
                logger.info(
                    f"{LOG} 复用本地原文缓存 ({meta.bvid} cid={meta.cid}，{len(cached_transcript.lines)} 句)，跳过 ASR"
                )
                track = SubtitleTrack(
                    items=[
                        RawSubtitleItem(start=line.start, end=line.end, content=line.text)
                        for line in cached_transcript.lines
                    ],
                    source=cached_transcript.source or "asr",
                    lang="cached",
                )
            elif self.cfg.asr_provider != "none":
                stream_info = await self._run_in_pool(
                    client.get_stream_info, meta.bvid, meta.cid
                )
                early_gameplay = is_gameplay(
                    meta, extra_text=extra_text, mode=self.cfg.gameplay_mode
                )
                if early_gameplay and stream_info is not None and stream_info.ok:
                    # 游戏实况必定走画面；ASR 与单次解码互不依赖，先并行起来
                    job.stage = "并行：ASR 转录 + 画面采样"
                    provisional_plan = GatingPlan(
                        mode=ProcessingMode.VISUAL_MEME,
                        reason="gameplay prefetch",
                        need_frames=True,
                        target_frame_count=plan_frame_count(
                            meta.duration, 0, False, gameplay=True
                        ),
                        system_prompt_type="gameplay",
                        gameplay=True,
                        need_hud=True,
                        hud_max_sheets=max(1, min(12, int(self.cfg.hud_sheet_max or 6))),
                    )
                    asr_result, sample_result = await asyncio.gather(
                        self._run_asr(job, meta, stream_info, client.media_headers()),
                        self._collect_frame_evidence(
                            job, client, meta, provisional_plan, stream_info
                        ),
                        return_exceptions=True,
                    )
                    asr_track = (
                        asr_result
                        if isinstance(asr_result, SubtitleTrack)
                        else SubtitleTrack(error=f"asr_task:{asr_result}")
                    )
                    if isinstance(sample_result, tuple):
                        prefetched_evidence = sample_result
                    else:
                        logger.warning(f"{LOG} 并行画面采样失败: {sample_result}")
                else:
                    job.stage = "音轨分块与ASR转录"
                    asr_track = await self._run_asr(
                        job, meta, stream_info, client.media_headers()
                    )
                if asr_track.ok:
                    track = asr_track

        # 4. 核心清洗流水线（内部会再次评估字幕可信度）
        job.stage = "智能降噪与清洗"
        bundle = run_clean_pipeline(
            meta,
            track.items,
            comments,
            danmaku_list,
            subtitle_track=track,
            gameplay_mode=self.cfg.gameplay_mode,
            view_points=view_points,
            pbp_data=pbp_data,
            extra_text=extra_text,
        )
        await self._save_transcript(bundle)

        # 5. 门控路由裁决（注入用户提问与图文混合开关）
        plan = self._router.decide(
            bundle,
            self.cfg.hud_sheet_max,
            question=question,
            hybrid_enabled=self.cfg.hybrid_visual_enabled,
        )
        logger.info(f"{LOG} 门控决策完成 -> 模式: {plan.mode.value} | 理由: {plan.reason}")

        # 6. 画面证据：优先 videoshot（HYBRID）或单次解码产出场景联表 + HUD
        images: list[str] = []
        evidence: EvidenceBundle | None = None
        if plan.need_frames:
            if (
                prefetched_evidence is not None
                and prefetched_evidence[0] is not None
                and plan.gameplay
            ):
                evidence, images = prefetched_evidence
                job.stage = "复用并行采样结果"
            else:
                job.stage = "采样画面证据"
                evidence, images = await self._collect_frame_evidence(
                    job, client, meta, plan, stream_info
                )

        # 7. 唤醒模型进行客观事实与结构化提炼
        job.stage = "提炼结构化分析报告"
        analysis_prompt = build_analysis_input(
            bundle, plan, question=question or None, evidence=evidence
        )
        system_prompt = pick_system_prompt(plan)

        provider_id = self.cfg.vision_provider_id
        prompt_for_subset = (
            lambda indices: build_analysis_input(
                bundle,
                plan,
                question=question or None,
                evidence=evidence.subset(indices),
            )
            if evidence is not None
            else analysis_prompt
        )
        digest = await self._call_subagent(
            analysis_prompt,
            images,
            system_prompt,
            provider_id,
            event.unified_msg_origin,
            evidence=evidence,
            prompt_for_subset=prompt_for_subset,
        )
        return digest, bundle, images

    async def _run_asr(
        self, job: ActiveJob, meta, stream_info, headers: dict | None = None
    ) -> SubtitleTrack:
        """长音频并发分块转录（Semaphore=3）：保留真实段时间戳并按领域隔离术语表。"""
        engine = self._get_asr_engine()
        if engine is None or stream_info is None or not stream_info.audio_url:
            return SubtitleTrack()

        headers = headers or {}
        total = max(0, min(int(meta.duration), int(self.cfg.asr_max_seconds)))
        if total <= 0:
            return SubtitleTrack()
        chunk = max(60, min(int(self.cfg.asr_chunk_seconds), 600))
        items: list[RawSubtitleItem] = []
        failures = 0
        referer = headers.get("Referer", "https://www.bilibili.com/")
        user_agent = headers.get("User-Agent", "")
        cookie = headers.get("Cookie", "")
        cache_key = self._cache_key(meta)
        domain_hints = f"{meta.title} {' '.join(meta.tags or [])}".strip()
        full_file = PLUGIN_DATA_DIR / "cache" / f"asr_{cache_key}_full.mp3"
        use_full = False

        # 长音频先整段拉一次，再本地切块；只有整段抽取失败才回到逐块连 CDN
        if total > chunk:
            full_file.unlink(missing_ok=True)
            job.stage = "整段抽取音频"
            use_full = await self._run_in_pool(
                self._media_extractor.extract_asr_audio,
                stream_info.audio_url,
                full_file,
                int(total),
                0.0,
                referer,
                user_agent,
                cookie,
                timeout=180,
            )
            if use_full:
                logger.info(f"{LOG} ASR 整段音频已缓存，后续本地切块（{total}s）")

        asr_sem = asyncio.Semaphore(3)
        chunk_offsets = list(range(0, total, chunk))

        async def _transcribe_chunk(offset: int) -> tuple[int, list[RawSubtitleItem], bool]:
            duration = min(chunk, total - offset)
            cache_file = PLUGIN_DATA_DIR / "cache" / f"asr_{cache_key}_{offset}.mp3"
            async with asr_sem:
                if use_full:
                    ok = await self._run_in_pool(
                        self._media_extractor.slice_audio,
                        full_file,
                        cache_file,
                        float(offset),
                        int(duration),
                    )
                    if not ok:
                        logger.warning(f"{LOG} 本地切块 {offset}s 失败，回退 CDN 抽取")
                        ok = await self._run_in_pool(
                            self._media_extractor.extract_asr_audio,
                            stream_info.audio_url,
                            cache_file,
                            int(duration),
                            float(offset),
                            referer,
                            user_agent,
                            cookie,
                            timeout=120,
                        )
                else:
                    ok = await self._run_in_pool(
                        self._media_extractor.extract_asr_audio,
                        stream_info.audio_url,
                        cache_file,
                        int(duration),
                        float(offset),
                        referer,
                        user_agent,
                        cookie,
                        timeout=120,
                    )
                if not ok:
                    return offset, [], True
                try:
                    audio_bytes = cache_file.read_bytes()
                    asr_res = await self._run_in_pool(
                        engine.transcribe,
                        audio_bytes,
                        "mp3",
                        "auto",
                        timeout=max(60, min(180, int(duration))),
                    )
                except Exception as exc:
                    logger.warning(f"{LOG} ASR 分块 {offset}s 失败: {exc}")
                    return offset, [], True
                finally:
                    cache_file.unlink(missing_ok=True)

                segments = getattr(asr_res, "segments", None) or []
                if segments:
                    chunk_items = convert_asr_segments_to_subtitles(
                        segments,
                        offset=float(offset),
                        domain_hints=domain_hints,
                    )
                    return offset, chunk_items, False

                text = getattr(asr_res, "text", "") or ""
                if not text:
                    return offset, [], False
                chunk_items = [
                    RawSubtitleItem(
                        start=round(item.start + offset, 2),
                        end=round(item.end + offset, 2),
                        content=item.content,
                    )
                    for item in convert_asr_text_to_subtitles(
                        text, float(duration), domain_hints=domain_hints
                    )
                ]
                return offset, chunk_items, False

        try:
            results = await asyncio.gather(
                *(_transcribe_chunk(offset) for offset in chunk_offsets)
            )
            results.sort(key=lambda item: item[0])
            for _offset, chunk_items, failed in results:
                if failed:
                    failures += 1
                items.extend(chunk_items)
        finally:
            full_file.unlink(missing_ok=True)

        if not items:
            logger.info(f"{LOG} ASR 未产出可用台词（失败块 {failures}）")
            return SubtitleTrack(error=f"asr_empty:{failures}")
        logger.info(f"{LOG} ASR 转录完成：{len(items)} 句，失败块 {failures}")
        return SubtitleTrack(items=items, source="asr", lang="auto")

    async def _collect_videoshot_evidence(
        self,
        client: BiliClient,
        meta,
        workdir: Path,
        target_count: int,
        anchor_times: list[float] | None = None,
        note_prefix: str = "B站原生雪碧图采样（零视频流解码）",
    ) -> tuple[EvidenceBundle | None, list[str]]:
        """使用 B 站原生 videoshot 雪碧图快速拼出场景联表，无需拉流与 ffmpeg。"""
        shot = await self._run_in_pool(client.get_videoshot, meta.bvid, meta.cid)
        if not shot or not getattr(shot, "ok", False):
            return None, []
        sampling = await self._run_in_pool(
            sample_videoshot,
            shot,
            float(meta.duration),
            workdir,
            client.request_raw,
            max(1, int(target_count or 6)),
            anchor_times or None,
        )
        if not sampling.ok:
            logger.warning(f"{LOG} videoshot 裁切未产出有效帧: {sampling.error}")
            return None, []

        chosen = sampling.thumbs
        images: list[str] = []
        sheets: list[SheetInfo] = []
        for sheet_no, start in enumerate(range(0, len(chosen), 6), start=1):
            group = chosen[start : start + 6]
            path = await self._run_in_pool(
                compose_contact_sheet,
                group,
                workdir / f"videoshot_sheet_{sheet_no:02d}.jpg",
            )
            if not path:
                continue
            images.append(str(path))
            sheets.append(
                SheetInfo(
                    index=len(images),
                    kind="scene",
                    start=group[0].time,
                    end=group[-1].time,
                    cells=len(group),
                    sheet_no=sheet_no,
                )
            )
        if not images:
            return None, []
        cleanup_old_frames(
            PLUGIN_DATA_DIR / "frames",
            self._cache_key(meta),
            max_dirs=max(2, self.cfg.keep_frame_dirs),
        )
        return (
            EvidenceBundle(
                sheets=sheets,
                frame_times=[s.time for s in chosen],
                hud_interval=0.0,
                sample_note=f"{note_prefix}，共 {len(chosen)} 帧。",
            ),
            images,
        )

    async def _collect_frame_evidence(
        self, job: ActiveJob, client: BiliClient, meta, plan: GatingPlan, stream_info=None
    ) -> tuple[EvidenceBundle | None, list[str]]:
        """采样并编排证据图。返回 (证据索引, 图片路径列表)，图片顺序与索引一致。"""
        workdir = PLUGIN_DATA_DIR / "frames" / self._cache_key(meta)

        if getattr(plan, "prefer_videoshot", False):
            job.stage = "拉取雪碧图轻采样"
            vs_ev, vs_imgs = await self._collect_videoshot_evidence(
                client,
                meta,
                workdir,
                plan.target_frame_count or 6,
                getattr(plan, "anchor_timestamps", None),
            )
            if vs_ev is not None and vs_imgs:
                return vs_ev, vs_imgs
            logger.info(f"{LOG} videoshot 不可用，回退 ffmpeg 采样")

        if stream_info is None:
            stream_info = await self._run_in_pool(client.get_stream_info, meta.bvid, meta.cid)
        if stream_info is None or not stream_info.ok:
            logger.warning(f"{LOG} 没有可用视频流，尝试 videoshot 兜底")
            if not getattr(plan, "prefer_videoshot", False):
                vs_ev, vs_imgs = await self._collect_videoshot_evidence(
                    client,
                    meta,
                    workdir,
                    plan.target_frame_count or 6,
                    getattr(plan, "anchor_timestamps", None),
                    note_prefix="视频流不可用，降级为 B站雪碧图采样",
                )
                if vs_ev is not None and vs_imgs:
                    return vs_ev, vs_imgs
            return None, []

        headers = client.media_headers()
        hud_gap = (
            hud_interval(meta.duration, plan.hud_max_sheets or self.cfg.hud_sheet_max, 32)
            if plan.need_hud
            else 0.0
        )
        job.stage = "单次解码采样（场景帧 + HUD）"
        sampling = await self._run_in_pool(
            functools.partial(
                sample_stream,
                stream_info.video_url,
                float(meta.duration),
                workdir,
                self._media_extractor.get_ffmpeg_exe(),
                headers.get("Referer", "https://www.bilibili.com/"),
                headers.get("User-Agent", ""),
                headers.get("Cookie", ""),
                None,
                hud_gap,
                portrait=bool(stream_info.height > stream_info.width),
                source_width=int(stream_info.width or 0),
                source_height=int(stream_info.height or 0),
            )
        )
        if not sampling.ok:
            logger.warning(f"{LOG} 采样失败，回退逐点截帧: {sampling.error}")
            return await self._fallback_frame_evidence(
                client, workdir, meta, plan, stream_info, headers
            )

        job.stage = "编排场景联表"
        thumbs = sampling.thumbs
        changes, brightness = analyze_changes([s.thumb for s in thumbs])
        selection = select_scene_times(
            [s.time for s in thumbs],
            changes,
            min(plan.target_frame_count or 12, self.cfg.frame_budget_cap),
            meta.duration,
            brightness=brightness,
            anchor_times=getattr(plan, "anchor_timestamps", None) or None,
        )
        by_time = {round(s.time, 1): s for s in thumbs}
        chosen = []
        for ts in selection.times:
            sample = by_time.get(round(ts, 1))
            if sample is None and thumbs:
                sample = min(thumbs, key=lambda s: abs(s.time - ts))
            if sample is not None:
                chosen.append(sample)

        images: list[str] = []
        sheets: list[SheetInfo] = []

        # HUD 必须排在场景前面：模型/Provider 有图片数量上限时，先保住操作轴证据
        if plan.need_hud and sampling.huds:
            job.stage = "编排操作栏时间带"
            cell_count = 32
            for sheet_no, start in enumerate(range(0, len(sampling.huds), cell_count), start=1):
                group = sampling.huds[start : start + cell_count]
                path = await self._run_in_pool(
                    compose_hud_sheet,
                    group,
                    workdir / f"hud_{sheet_no:02d}.jpg",
                    portrait=bool(stream_info.height > stream_info.width),
                )
                if not path:
                    continue
                images.append(str(path))
                sheets.append(
                    SheetInfo(
                        index=len(images),
                        kind="hud",
                        start=group[0].time,
                        end=group[-1].time,
                        cells=len(group),
                        interval=sampling.hud_interval,
                        sheet_no=sheet_no,
                    )
                )

        job.stage = "编排场景联表"
        for sheet_no, start in enumerate(range(0, len(chosen), 6), start=1):
            group = chosen[start : start + 6]
            path = await self._run_in_pool(
                compose_contact_sheet, group, workdir / f"scene_{sheet_no:02d}.jpg"
            )
            if not path:
                continue
            images.append(str(path))
            sheets.append(
                SheetInfo(
                    index=len(images),
                    kind="scene",
                    start=group[0].time,
                    end=group[-1].time,
                    cells=len(group),
                    sheet_no=sheet_no,
                )
            )

        cleanup_old_frames(
            PLUGIN_DATA_DIR / "frames",
            self._cache_key(meta),
            max_dirs=max(2, self.cfg.keep_frame_dirs),
        )
        if not images:
            return None, []
        return (
            EvidenceBundle(
                sheets=sheets,
                frame_times=[s.time for s in chosen],
                hud_interval=sampling.hud_interval,
                sample_note=(
                    f"缩略图 {sampling.thumb_count} 张（{sampling.thumb_fps:.2f} fps），"
                    f"HUD 裁片 {sampling.hud_count} 张；图像均为原始截取，未做内容修改。"
                ),
            ),
            images,
        )

    async def _fallback_frame_evidence(
        self, client: BiliClient, workdir: Path, meta, plan: GatingPlan, stream_info, headers: dict
    ) -> tuple[EvidenceBundle | None, list[str]]:
        """单次解码不可用时的兜底：按门控时间点逐张截帧（含 Cookie），失败再降级雪碧图。"""
        timestamps = [t for t in plan.target_frame_timestamps[:12] if 0 < t < meta.duration]
        if timestamps:
            out_dir = workdir / "fallback"
            frames = await self._run_in_pool(
                self._media_extractor.extract_frames,
                stream_info.video_url,
                timestamps,
                out_dir,
                720,
                headers.get("Referer", "https://www.bilibili.com/"),
                headers.get("User-Agent", ""),
                headers.get("Cookie", ""),
            )
            if frames:
                samples = [
                    Sample(index=i + 1, time=ts, thumb=path)
                    for i, (path, ts) in enumerate(frames)
                ]
                path = await self._run_in_pool(
                    compose_contact_sheet, samples, workdir / "scene_fallback.jpg"
                )
                if path:
                    return (
                        EvidenceBundle(
                            sheets=[
                                SheetInfo(
                                    index=1,
                                    kind="scene",
                                    start=samples[0].time,
                                    end=samples[-1].time,
                                    cells=len(samples),
                                )
                            ],
                            frame_times=[s.time for s in samples],
                            hud_interval=0.0,
                            sample_note="逐点截帧兜底（未启用单次解码采样）",
                        ),
                        [str(path)],
                    )

        # 最后兜底：尝试 B 站原生雪碧图
        return await self._collect_videoshot_evidence(
            client,
            meta,
            workdir,
            plan.target_frame_count or 6,
            getattr(plan, "anchor_timestamps", None),
            note_prefix="逐点截帧失败，降级为 B站雪碧图采样",
        )

    async def _global_provider(self):
        """取 AstrBot 全局默认对话模型（不带 umo，避免被会话隔离覆盖）。"""
        try:
            return await self.context.get_using_provider_async()
        except Exception as exc:
            logger.warning(f"{LOG} 获取全局默认 Provider 失败: {exc}")
            return None

    async def _session_provider(self, umo: str = ""):
        """取当前会话正在使用的主模型 Provider；失败返回 None。"""
        try:
            return await self.context.get_using_provider_async(umo=umo or None)
        except Exception as exc:
            logger.warning(f"{LOG} 获取当前会话 Provider 失败: {exc}")
            return None

    @staticmethod
    def _provider_id(provider) -> str:
        return str((getattr(provider, "provider_config", None) or {}).get("id") or "")

    async def _call_subagent(
        self,
        prompt: str,
        image_paths: list[str],
        system_prompt: str,
        provider_id: str,
        umo: str = "",
        *,
        evidence: EvidenceBundle | None = None,
        prompt_for_subset=None,
    ) -> str:
        """调用子代理提炼客观事实笔记。

        未配置 vision_provider_id 时，跟随 **AstrBot 全局默认对话模型**
        （`context.get_using_provider_async()` 不带 umo，避免会话隔离影响）；
        全局模型不可用时才回退当前会话模型，再回退 Provider.text_chat。
        """
        gen_kwargs: dict = {
            "prompt": prompt,
            "system_prompt": system_prompt,
            "request_max_retries": 2,
        }
        if image_paths:
            gen_kwargs["image_urls"] = image_paths

        provider = None
        if provider_id:
            logger.info(f"{LOG} 视觉子代理：使用指定 Provider {provider_id}")
        else:
            provider = await self._global_provider()
            if provider is None:
                provider = await self._session_provider(umo)
            if provider is None:
                logger.error(f"{LOG} 未配置 vision_provider_id，且 AstrBot 没有可用的全局/会话对话模型")
                return "（当前没有可用的对话模型 Provider，视频分析报告无法生成）"
            provider_id = self._provider_id(provider)
            logger.info(
                f"{LOG} 视觉子代理：跟随 AstrBot 全局默认模型 {provider_id or provider.meta().id}"
            )

        # 证据图超限时优先保留 HUD：全部图 -> HUD + 1 张场景 -> 纯文本
        all_indices = list(range(1, len(image_paths) + 1))
        attempts: list[tuple[list[int], list[str]]] = []
        if image_paths:
            attempts.append((all_indices, list(image_paths)))
            if len(image_paths) > 4:
                indices = fallback_image_indices(evidence)
                if indices and indices != all_indices:
                    attempts.append(
                        (indices, [image_paths[i - 1] for i in indices if 0 < i <= len(image_paths)])
                    )
        attempts.append(([], []))

        last_error = ""
        for indices, image_set in attempts:
            call_kwargs = dict(gen_kwargs)
            call_kwargs.pop("image_urls", None)
            if image_set:
                call_kwargs["image_urls"] = image_set
            if prompt_for_subset is not None and indices != all_indices:
                try:
                    call_kwargs["prompt"] = prompt_for_subset(set(indices))
                except Exception as exc:
                    logger.warning(f"{LOG} 降级提示词重建失败，沿用完整提示词: {exc}")
            if provider_id:
                try:
                    resp = await self.context.llm_generate(chat_provider_id=provider_id, **call_kwargs)
                    return getattr(resp, "completion_text", "") or ""
                except Exception as exc:
                    last_error = str(exc)
                    logger.warning(
                        f"{LOG} 子代理调用失败(provider={provider_id}, images={len(image_set)}): {exc}"
                    )
            if provider is None:
                provider = await self._global_provider() or await self._session_provider(umo)
            if provider is not None:
                try:
                    resp = await provider.text_chat(**call_kwargs)
                    return getattr(resp, "completion_text", "") or ""
                except Exception as exc:
                    last_error = str(exc)
                    logger.warning(
                        f"{LOG} 兜底子代理调用失败(images={len(image_set)}): {exc}"
                    )
        logger.error(f"{LOG} 子代理全部重试均失败: {last_error}")
        return "（子代理观察超时或异常）"

    # -- 指令集 -------------------------------------------------------

    @filter.command("看视频", alias=["bwatch"])
    async def cmd_watch(self, event: AstrMessageEvent):
        """指令触发看视频"""
        umo = event.unified_msg_origin
        if umo in self._active_jobs or umo in self._pending_triggers:
            yield event.plain_result("正在看视频中，请稍候片刻～")
            return

        text = getattr(event, "message_str", "") or ""
        client = self._get_bili_client()
        ref = await self._run_in_pool(client.resolve_ref, text)
        if not ref.startswith("BV") and not ref.lower().startswith("av"):
            card_url = extract_bilibili_card_url(event)
            if card_url:
                ref = await self._run_in_pool(client.resolve_ref, card_url)

        if not ref.startswith("BV") and not ref.lower().startswith("av"):
            yield event.plain_result("用法：/看视频 <B站链接或BV号> [可选提问]")
            return

        if not self._cooldown_ok(umo):
            yield event.plain_result("操作太频繁啦，稍等几秒再看吧～")
            return

        if not self._quota_ok(event):
            yield event.plain_result("今天的观看次数已用完啦！")
            return

        question = self._extract_user_question(text, ref)
        self._pending_triggers[umo] = {"ref": ref, "question": question}
        event.should_call_llm(True)

    @filter.command("看帧", alias=["bframe"])
    async def cmd_frame(self, event: AstrMessageEvent):
        """查看当前会话最近视频某一时刻的 1080P 画面，可选局部放大区域。"""
        umo = event.unified_msg_origin
        record = self._session_store.get(umo)
        if record is None:
            yield event.plain_result("最近没有看过的视频；请先让我看一个视频再使用 /看帧。")
            return

        text = getattr(event, "message_str", "") or ""
        tokens = text.strip().split()
        # 去掉指令本身（如 /看帧、/bframe、看帧）
        args = tokens[1:] if len(tokens) > 1 else []
        if not args:
            yield event.plain_result(
                "用法：/看帧 <时间点(如 02:30 或 90)> [top|bottom|center|left|right]"
            )
            return

        time_str = args[0]
        region = args[1].strip().lower() if len(args) >= 2 else "none"
        if region not in _VALID_FRAME_REGIONS:
            yield event.plain_result(
                "区域参数无效，可选：top / bottom / center / left / right。"
            )
            return

        target = parse_time_point(time_str)
        if target is None:
            yield event.plain_result("时间点格式不对，请用秒数、mm:ss 或 hh:mm:ss。")
            return

        meta = record.bundle.meta
        if meta.duration and target > meta.duration:
            yield event.plain_result(
                f"这个视频只有 {meta.duration} 秒，没有 {time_str} 这个时间点。"
            )
            return

        workdir = PLUGIN_DATA_DIR / "frames" / self._cache_key(meta)
        out_dir = workdir / "requested"
        frame_path: Path | None = None
        actual = target
        client = self._get_bili_client()
        try:
            info = await self._run_in_pool(client.get_stream_info, meta.bvid, meta.cid)
            if info and info.ok:
                headers = client.media_headers()
                pairs = await self._run_in_pool(
                    self._media_extractor.extract_frames,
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
            cached = await self._run_in_pool(find_cached_frame, workdir, target, 2.5)
            if cached is not None:
                frame_path, actual = cached

        if frame_path is None:
            yield event.plain_result("这次没截到图（可能网络/风控），稍后再试。")
            return

        chain: list = [
            Plain(f"《{meta.title}》 {format_time_point(actual)} 画面："),
            Image.fromFileSystem(str(frame_path)),
        ]
        if region != "none":
            cropped = await self._run_in_pool(crop_frame_region, frame_path, region)
            if cropped is not None:
                chain.append(Plain(f"\n局部放大（{region}）："))
                chain.append(Image.fromFileSystem(str(cropped)))
        await event.send(MessageChain(chain))

    @filter.command("看主页", alias=["bup"])
    async def cmd_up(self, event: AstrMessageEvent):
        """查询 UP 主空间信息与近期投稿"""
        text = getattr(event, "message_str", "") or ""
        parts = text.split(maxsplit=1)
        query = parts[1].strip() if len(parts) > 1 else ""
        if not query:
            event.should_call_llm(True)
            yield event.plain_result("用法：/看主页 <UID / 空间链接>")
            return

        uid_str = normalize_up_query(query)
        if not uid_str.isdigit():
            event.should_call_llm(True)
            yield event.plain_result("请输入有效的纯数字 UID 或 B 站空间链接～")
            return

        client = self._get_bili_client()
        try:
            profile = await self._run_in_pool(fetch_up_profile, client, int(uid_str))
            lines = [
                f"【UP 主：{profile.name}】",
                f"• 等级: LV{profile.level} | 粉丝数: {profile.fans} | 投稿数: {profile.archive_count}",
                f"• 签名: {profile.sign or '（无个性签名）'}",
            ]
            if profile.recent_archives:
                lines.append("• 近期投稿:")
                for arc in profile.recent_archives:
                    lines.append(f"  - {arc}")
            yield event.plain_result("\n".join(lines))
        except Exception as exc:
            logger.warning(f"{LOG} 查询 UP 主页失败: {exc}")
            yield event.plain_result("查询 UP 主页失败，可能接口风控或用户不存在。")

    @filter.command("bili登录", alias=["bili_login"])
    async def cmd_login(self, event: AstrMessageEvent):
        """[管理员] 申请 B 站扫码登录二维码"""
        if not self._is_admin(event):
            yield event.plain_result("只有管理员可以操作扫码登录哦～")
            return

        try:
            session = await self._run_in_pool(
                self._qr_service.request_qrcode, PLUGIN_DATA_DIR / "qrcode"
            )
        except Exception as exc:
            yield event.plain_result(f"申请登录二维码失败：{exc}")
            return

        msg_chain: list = [
            Plain("请使用【哔哩哔哩手机客户端】扫描下方二维码登录（180秒内有效）：\n")
        ]
        if session.qr_image_path:
            msg_chain.append(Image.fromFileSystem(str(session.qr_image_path)))
        else:
            msg_chain.append(Plain("（本地未安装 qrcode 库，无法渲染二维码图片）\n"))
        msg_chain.append(Plain(f"\n若图片无法显示，请直接在手机浏览器打开：\n{session.url}"))
        await event.send(MessageChain(msg_chain))

        # 启动后台异步轮询任务
        asyncio.create_task(self._poll_login_task(event, session.qrcode_key))

    async def _poll_login_task(self, event: AstrMessageEvent, qrcode_key: str):
        """后台轮询扫码状态任务"""
        for _ in range(60):  # 60 次 * 3秒 = 180秒
            await asyncio.sleep(3)
            try:
                res = await self._run_in_pool(self._qr_service.poll_status, qrcode_key)
                if res.code == 0 and res.credentials:
                    # 登录成功！存盘并热重载
                    self._cred_manager.save(res.credentials)
                    # 验证并读取登录昵称
                    client = self._get_bili_client()
                    meta = await self._run_in_pool(client.get_json, "https://api.bilibili.com/x/web-interface/nav")
                    uname = (meta.get("data") or {}).get("uname", "B站用户")
                    uid = (meta.get("data") or {}).get("mid", "")
                    await event.send(
                        MessageChain([Plain(f"🎉 扫码登录成功！\n已成功绑定账号：{uname} (UID: {uid})\n1080P 高画质已解锁！")])
                    )
                    return
                elif res.code == 86038:  # 超时
                    await event.send(MessageChain([Plain("二维码已过期，请重新发送 /bili登录 申请。")]))
                    return
            except Exception as exc:
                logger.warning(f"{LOG} 轮询登录异常: {exc}")
                break

    @filter.command("bili注销", alias=["bili_logout"])
    async def cmd_logout(self, event: AstrMessageEvent):
        """[管理员] 清除本地保存的扫码登录凭据"""
        if not self._is_admin(event):
            yield event.plain_result("只有管理员可以操作注销哦～")
            return
        self._cred_manager.clear()
        yield event.plain_result("已成功注销并清除本地凭证，系统已自动回退到游客态或默认配置。")

    def _is_admin(self, event: AstrMessageEvent) -> bool:
        is_admin = getattr(event, "is_admin", False)
        return bool(is_admin() if callable(is_admin) else is_admin)

    @filter.command("bili状态", alias=["bili_status"])
    async def cmd_status(self, event: AstrMessageEvent):
        """检查登录凭据、画质与 ASR 状态"""
        has_qr_cred = self._cred_manager.has_valid_credential()
        sessdata = self._cred_manager.get_sessdata() or self.cfg.sessdata
        asr_prov = self.cfg.asr_provider

        status_text = "未登录 (游客态 360P/480P)"
        if has_qr_cred:
            status_text = "已登录 [扫码凭据，解锁 1080P 高清]"
        elif sessdata:
            status_text = "已登录 [来自独立配置/环境变量，解锁 1080P 高清]"

        style_labels = {
            "tool": "客观结构化报告 (tool)",
            "persona": "跟随主模型人设 (persona)",
            "brief": "极简要点速览 (brief)",
        }
        style_text = style_labels.get(self.cfg.delivery_style, self.cfg.delivery_style)
        hybrid_text = "已启用" if self.cfg.hybrid_visual_enabled else "已关闭"

        lines = [
            "【逐渐完善的预知眼 系统状态】",
            f"• 登录状态: {status_text}",
            f"• ASR 语音识别: {asr_prov.upper() if asr_prov != 'none' else '已禁用'}",
            f"• 交付风格: {style_text}",
            f"• 图文混合看图: {hybrid_text}",
            f"• FFmpeg 状态: {self._media_extractor.get_ffmpeg_exe()}",
        ]
        yield event.plain_result("\n".join(lines))

    # -- LLM Tools ---------------------------------------------------

    @filter.llm_tool(name="bilibili_watch")
    async def tool_watch(self, event: AstrMessageEvent, bvid: str, question: str = ""):
        """看一个 B 站视频，返回你刚才观看后看到的客观内容。

        Args:
            bvid(string): B站 BV 号、av 号或视频链接
            question(string): 可选；用户针对该视频的重点提问或关注的时间点
        """
        client = self._get_bili_client()
        ref = await self._run_in_pool(client.resolve_ref, bvid)
        if not ref.startswith("BV") and not ref.lower().startswith("av"):
            return "未识别到有效的 B 站视频标识。"

        q_text = (question or "").strip() or self._extract_user_question(bvid, ref)
        job = ActiveJob(started=time.monotonic(), stage="工具处理中", bvid=ref)
        self._active_jobs[event.unified_msg_origin] = job
        try:
            digest, bundle, images = await self._process_video_pipeline(
                job, ref, event, question=q_text
            )
            if digest and bundle:
                self._session_store.put(
                    event.unified_msg_origin, bundle, digest, frame_paths=images
                )
                return f"视频《{bundle.meta.title}》的客观结构化提炼报告如下：\n{digest}"
            return "视频处理失败，可能网络或接口风控，请稍后再试。"
        except Exception as exc:
            return f"看视频失败：{exc}"
        finally:
            self._active_jobs.pop(event.unified_msg_origin, None)

    # -- 原文缓存与二次查询 -------------------------------------------

    async def _save_transcript(self, bundle: CleanedVideoBundle) -> None:
        """把字幕/ASR 原文按 (bvid, cid) 落盘，供 bilibili_transcript 直接检索。"""
        track = bundle.subtitle_track
        if track is None or not track.items:
            return
        trust = bundle.subtitle_trust.level if bundle.subtitle_trust else "none"
        record = TranscriptRecord(
            bvid=bundle.meta.bvid,
            cid=bundle.meta.cid,
            title=bundle.meta.title,
            source=track.source,
            trust=trust,
            duration=float(bundle.meta.duration),
            lines=[
                TranscriptLine(start=item.start, end=item.end, text=item.content)
                for item in track.items
            ],
        )
        try:
            await self._run_in_pool(self._transcripts.save, record, bundle.meta.cid)
        except Exception as exc:
            logger.warning(f"{LOG} 原文缓存写入失败(不影响主流程): {exc}")

    def _last_video_bvid(self, umo: str) -> str:
        record = self._session_store.get(umo)
        return record.bundle.meta.bvid if record else ""

    @filter.llm_tool(name="bilibili_transcript")
    async def tool_transcript(
        self,
        event: AstrMessageEvent,
        keyword: str = "",
        start: str = "",
        end: str = "",
        bvid: str = "",
        limit: int = 20,
    ):
        """查询最近看过视频的字幕/ASR 原文，不重新看视频。需要原话、台词、具体时间点时使用。

        Args:
            keyword(string): 关键词，留空表示不限
            start(string): 起始时间，秒数或 mm:ss / hh:mm:ss，留空从头
            end(string): 结束时间，格式同上，留空到结尾
            bvid(string): 可选；不填则用当前会话最近看过的视频（支持传链接或 BV 号）
            limit(int): 最多返回多少句，默认 20
        """
        umo = event.unified_msg_origin
        raw_bvid = (bvid or "").strip()
        target = ""
        cid = 0
        resolved = ""
        requested_page = 0

        if raw_bvid:
            resolved = await self._run_in_pool(self._get_bili_client().resolve_ref, raw_bvid)
            requested_page = extract_page_number(resolved) or extract_page_number(raw_bvid)
            target = (resolved.split("?", 1)[0] if resolved else raw_bvid).strip()
        else:
            rec = self._session_store.get(umo)
            if rec:
                target = rec.bundle.meta.bvid
                cid = rec.bundle.meta.cid

        if not target:
            return "最近没有看过视频；先让我看一个视频，或直接提供 BV 号。"

        if not cid:
            if requested_page > 0:
                for rec in self._session_store.list_session_videos(umo):
                    if (
                        rec.bundle.meta.bvid.upper() == target.upper()
                        and rec.bundle.meta.page == requested_page
                    ):
                        cid = rec.bundle.meta.cid
                        break
            else:
                sess_rec = self._session_store.get(umo, target)
                if sess_rec:
                    cid = sess_rec.bundle.meta.cid

        if not cid and requested_page > 0:
            try:
                meta = await self._run_in_pool(
                    self._get_bili_client().get_video_meta, resolved or raw_bvid
                )
                if meta and meta.cid:
                    target = meta.bvid
                    cid = meta.cid
            except Exception:
                pass

        record = await self._run_in_pool(self._transcripts.get, target, cid)

        # 未指定 cid 且 {bvid}.json 不存在时，扫描 transcripts/{bvid}_*.json 或拉取元信息定位 cid
        if record is None and cid == 0:
            safe = "".join(ch for ch in target if ch.isalnum() or ch in "-_")
            if safe and self._transcripts.root.exists():
                candidates = sorted(
                    self._transcripts.root.glob(f"{safe}_*.json"),
                    key=lambda p: p.stat().st_mtime,
                    reverse=True,
                )
                for cand in candidates:
                    suffix = cand.stem[len(safe) + 1 :]
                    if suffix.isdigit():
                        cand_cid = int(suffix)
                        cand_rec = await self._run_in_pool(
                            self._transcripts.get, target, cand_cid
                        )
                        if cand_rec is not None:
                            cid = cand_cid
                            record = cand_rec
                            break
            if record is None:
                try:
                    meta = await self._run_in_pool(
                        self._get_bili_client().get_video_meta, resolved or raw_bvid or target
                    )
                    if meta and meta.cid:
                        target = meta.bvid
                        cid = meta.cid
                        record = await self._run_in_pool(self._transcripts.get, target, cid)
                except Exception:
                    pass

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
        hits = await self._run_in_pool(
            self._transcripts.search,
            target,
            keyword,
            start_s or 0.0,
            end_s,
            max(1, min(int(limit or 20), 60)),
            cid,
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

    @filter.llm_tool(name="bilibili_frame")
    async def tool_frame(
        self,
        event: AstrMessageEvent,
        time_point: str,
        bvid: str = "",
        end_time: str = "",
        region: str = "auto",
        send_to_chat: bool = False,
    ):
        """查看最近看过视频的某一帧或一段连续画面，支持局部放大与直接发送到聊天。

        Args:
            time_point(string): 时间点，秒数或 mm:ss / hh:mm:ss
            bvid(string): 可选；不填则用当前会话最近看过的视频
            end_time(string): 可选；结束时间，传入时截取 [time_point, end_time] 连续多帧并拼成联表
            region(string): 可选局部放大区域：auto / none / bottom / top / center / left / right
            send_to_chat(bool): 可选；为 true 时将高清截图直接发送到聊天窗口
        """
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
            ref = await self._run_in_pool(self._get_bili_client().resolve_ref, wanted)
            wanted_bv = (ref.split("?", 1)[0] if ref else wanted).strip()

        record = self._session_store.get(umo, wanted_bv)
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
        elif req_region in _VALID_FRAME_REGIONS:
            effective_region = req_region
        else:
            return text_result(
                "region 参数无效，可选：auto / none / bottom / top / center / left / right。"
            )

        client = self._get_bili_client()
        workdir = PLUGIN_DATA_DIR / "frames" / self._cache_key(meta)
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
                info = await self._run_in_pool(client.get_stream_info, meta.bvid, meta.cid)
                if not info or not info.ok:
                    return text_result("这次没拿到视频流（可能网络/风控），稍后再试。")
                headers = client.media_headers()
                pairs = await self._run_in_pool(
                    self._media_extractor.extract_frame_range,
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

            samples = [
                Sample(index=i + 1, time=ts, thumb=path)
                for i, (path, ts) in enumerate(pairs)
            ]
            sheet_path = await self._run_in_pool(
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
            return self._pack_frame_tool_result(
                header_text, payloads, CallToolResult, ImageContent, TextContent
            )

        # 单帧模式：不裁切且不发群时，优先命中本地采样帧缓存
        frame_path: Path | None = None
        actual = target
        if effective_region == "none" and not send_to_chat:
            cached = await self._run_in_pool(find_cached_frame, workdir, target, 1.5)
            if cached is not None:
                frame_path, actual = cached

        if frame_path is None:
            try:
                info = await self._run_in_pool(client.get_stream_info, meta.bvid, meta.cid)
                if info and info.ok:
                    headers = client.media_headers()
                    pairs = await self._run_in_pool(
                        self._media_extractor.extract_frames,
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
            cached = await self._run_in_pool(find_cached_frame, workdir, target, 2.5)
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
            cropped = await self._run_in_pool(
                crop_frame_region, frame_path, effective_region
            )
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
        return self._pack_frame_tool_result(
            header_text, payloads, CallToolResult, ImageContent, TextContent
        )

    @staticmethod
    def _pack_frame_tool_result(
        header_text: str,
        payloads: list[tuple[str, Path]],
        call_tool_result_cls,
        image_content_cls,
        text_content_cls,
    ):
        try:
            root = PLUGIN_DATA_DIR.resolve()
            content = [text_content_cls(type="text", text=header_text)]
            for label, path in payloads:
                data_path = Path(path).resolve()
                if not data_path.is_relative_to(root):
                    continue
                payload = base64.b64encode(data_path.read_bytes()).decode("ascii")
                mime = "image/png" if data_path.suffix.lower() == ".png" else "image/jpeg"
                content.append(text_content_cls(type="text", text=label))
                content.append(image_content_cls(type="image", data=payload, mimeType=mime))
            return call_tool_result_cls(content=content)
        except Exception as exc:
            logger.warning(f"{LOG} 读取截图失败: {exc}")
            return call_tool_result_cls(
                content=[text_content_cls(type="text", text="读取截图失败，稍后再试。")]
            )

    @staticmethod
    def _crop_hud(frame_path: Path) -> Path | None:
        """从整帧里裁出底栏 UI；裁切规则与采样器共用 hud_crop_fraction。"""
        return crop_hud_frame(frame_path)
