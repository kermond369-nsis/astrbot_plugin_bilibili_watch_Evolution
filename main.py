"""astrbot_plugin_bilibili_watch

v2.0 七分区架构 B 站多模态视频理解插件（薄 AstrBot 适配入口）。
子代理（眼睛）在隔离上下文提炼客观事实，主模型（脑子）以自身人设与语气自然发声。
"""

from __future__ import annotations

import asyncio
import functools
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

PLUGIN_DIR = Path(__file__).resolve().parent
if str(PLUGIN_DIR) not in sys.path:
    sys.path.insert(0, str(PLUGIN_DIR))

# 热重载模块刷新：仅清理归属本插件目录的 core 子模块，避免误伤其他插件的同名包
_PLUGIN_ROOT_RESOLVED = PLUGIN_DIR.resolve()
for _mod_name, _mod_obj in list(sys.modules.items()):
    if _mod_name != "core" and not _mod_name.startswith("core."):
        continue
    _mod_file = getattr(_mod_obj, "__file__", None)
    if _mod_file:
        try:
            if Path(_mod_file).resolve().is_relative_to(_PLUGIN_ROOT_RESOLVED):
                sys.modules.pop(_mod_name, None)
        except Exception:
            continue
    else:
        _paths = getattr(_mod_obj, "__path__", None) or ()
        try:
            if any(Path(p).resolve().is_relative_to(_PLUGIN_ROOT_RESOLVED) for p in _paths):
                sys.modules.pop(_mod_name, None)
        except Exception:
            continue

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.star import Context, Star
from astrbot.core.utils.astrbot_path import get_astrbot_plugin_data_path

from core.bili.auth import BiliQrLoginService, CredentialManager
from core.bot.commands import (
    handle_cmd_frame,
    handle_cmd_login,
    handle_cmd_logout,
    handle_cmd_status,
    handle_cmd_up,
    handle_cmd_watch,
)
from core.bot.tools import tool_frame, tool_transcript, tool_up, tool_watch
from core.bot.triggers import (
    handle_llm_request,
    handle_message_detect,
    handle_waiting_notice,
)
from core.config import AppConfig
from core.engine.guard import GuardManager
from core.engine.orchestrator import VideoOrchestrator
from core.engine.session import SessionStore
from core.engine.subagent import SubagentRunner
from core.engine.transcript import TranscriptStore
from core.vision.ffmpeg import MediaExtractor
from core.web.api import PluginWebAPI

PLUGIN_NAME = "astrbot_plugin_bilibili_watch"
PLUGIN_VERSION = "2.0.0"  # 与 metadata.yaml 保持一致
LOG = "[预知眼]"

PLUGIN_DATA_DIR = Path(get_astrbot_plugin_data_path()) / PLUGIN_NAME


class BilibiliWatchPlugin(Star):
    """AstrBot 插件薄适配层：负责组件装配与事件/指令/工具注册。"""

    def __init__(self, context: Context, config=None):
        super().__init__(context)
        self.version = PLUGIN_VERSION
        self.data_dir = PLUGIN_DATA_DIR
        self._plugin_config = config if isinstance(config, dict) else None
        self.cfg = AppConfig.load(PLUGIN_DIR, config)
        PLUGIN_DATA_DIR.mkdir(parents=True, exist_ok=True)

        self._cred_manager = CredentialManager(PLUGIN_DATA_DIR)
        self._qr_service = BiliQrLoginService()
        self._media_extractor = MediaExtractor(self.cfg.ffmpeg_path)
        self._session_store = SessionStore(ttl_seconds=1800)
        self._transcripts = TranscriptStore(
            PLUGIN_DATA_DIR / "transcripts",
            ttl_hours=self.cfg.transcript_ttl_hours,
        )
        self._guard = GuardManager(self.cfg)
        self._active_jobs = self._guard.active_jobs

        self._executor = ThreadPoolExecutor(max_workers=4, thread_name_prefix="bili-watch")
        self._subagent = SubagentRunner(context, self.cfg)
        self._orchestrator = VideoOrchestrator(
            context=context,
            cfg=self.cfg,
            data_dir=PLUGIN_DATA_DIR,
            cred_manager=self._cred_manager,
            media_extractor=self._media_extractor,
            transcripts=self._transcripts,
            session_store=self._session_store,
            subagent=self._subagent,
            executor=self._executor,
        )

        self._web_api = PluginWebAPI(
            self,
            plugin_root=PLUGIN_DIR,
            data_dir=PLUGIN_DATA_DIR,
            plugin_name=PLUGIN_NAME,
            version=PLUGIN_VERSION,
        )
        self._web_api.register(context)
        logger.info(f"{LOG} 插件已加载 (版本 {PLUGIN_VERSION}，v2.0 七分区多模态感知架构)")

    async def terminate(self) -> None:
        try:
            self._executor.shutdown(wait=False, cancel_futures=True)
        except Exception as exc:
            logger.debug(f"{LOG} 关闭线程池时出现异常: {exc}")
        self._guard.clear()
        self._orchestrator.clear_caches()
        logger.info(f"{LOG} 插件已卸载")

    # -- 供 Web API 与 bot 适配层复用的轻量委托 -----------------------

    async def _run_in_pool(self, func, *args, **kwargs):
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(
            self._executor,
            functools.partial(func, *args, **kwargs),
        )

    def _get_bili_client(self):
        return self._orchestrator.get_bili_client()

    async def _global_provider(self):
        return await self._subagent._global_provider()

    # -- 事件触发与主模型注入 -----------------------------------------

    @filter.event_message_type(filter.EventMessageType.ALL, priority=1001)
    async def on_waiting_notice(self, event: AstrMessageEvent):
        """安抚状态拦截：看片过程中群友若催促，发送耗时安抚，同时放行核心指令。"""
        await handle_waiting_notice(self, event)

    @filter.event_message_type(filter.EventMessageType.ALL, priority=1000)
    async def on_message_detect(self, event: AstrMessageEvent):
        """自然语言触发：@bot 带有 B 站链接或小程序卡片时登记任务。"""
        await handle_message_detect(self, event)

    @filter.on_llm_request(priority=900)
    async def on_llm_request_hook(self, event: AstrMessageEvent, req):
        """在主模型发起回复前，处理视频或注入会话追问/对比记忆。"""
        await handle_llm_request(self, event, req)

    # -- 显式斜杠指令 -------------------------------------------------

    @filter.command("看视频", alias=["bwatch"])
    async def cmd_watch(self, event: AstrMessageEvent):
        """指令触发看视频。"""
        reply = await handle_cmd_watch(self, event)
        if reply:
            yield event.plain_result(reply)

    @filter.command("看帧", alias=["bframe"])
    async def cmd_frame(self, event: AstrMessageEvent):
        """查看当前会话最近视频某一时刻的 1080P 画面，可选局部放大区域。"""
        reply = await handle_cmd_frame(self, event)
        if reply:
            yield event.plain_result(reply)

    @filter.command("看主页", alias=["bup"])
    async def cmd_up(self, event: AstrMessageEvent):
        """查询 UP 主空间信息与近期投稿（支持 UID / 空间链接 / 昵称搜索）。"""
        yield event.plain_result(await handle_cmd_up(self, event))

    @filter.command("bili登录", alias=["bili_login"])
    async def cmd_login(self, event: AstrMessageEvent):
        """[管理员] 申请 B 站扫码登录二维码。"""
        reply = await handle_cmd_login(self, event)
        if reply:
            yield event.plain_result(reply)

    @filter.command("bili注销", alias=["bili_logout"])
    async def cmd_logout(self, event: AstrMessageEvent):
        """[管理员] 清除本地保存的扫码登录凭据。"""
        yield event.plain_result(await handle_cmd_logout(self, event))

    @filter.command("bili状态", alias=["bili_status"])
    async def cmd_status(self, event: AstrMessageEvent):
        """检查登录凭据、刷新建议、画质与 ASR 状态。"""
        yield event.plain_result(await handle_cmd_status(self, event))

    # -- 4 个 LLM Tools -----------------------------------------------

    @filter.llm_tool(name="bilibili_watch")
    async def tool_watch(self, event: AstrMessageEvent, bvid: str, question: str = ""):
        """看一个 B 站视频，返回客观结构化提炼报告。

        Args:
            bvid(string): B站 BV 号、av 号或视频链接
            question(string): 可选；用户针对该视频的重点提问或关注的时间点
        """
        return await tool_watch(self, event, bvid=bvid, question=question)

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
        return await tool_transcript(
            self, event, keyword=keyword, start=start, end=end, bvid=bvid, limit=limit
        )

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
        return await tool_frame(
            self,
            event,
            time_point=time_point,
            bvid=bvid,
            end_time=end_time,
            region=region,
            send_to_chat=send_to_chat,
        )

    @filter.llm_tool(name="bilibili_up")
    async def tool_up(self, event: AstrMessageEvent, query: str):
        """查询 B 站 UP 主主页信息、粉丝与近期投稿，支持 UID、空间链接或按昵称搜索。

        Args:
            query(string): UP 主的数字 UID、空间链接（space.bilibili.com/<uid>）或昵称关键词
        """
        return await tool_up(self, event, query=query)
