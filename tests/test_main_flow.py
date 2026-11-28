"""main.py 端到端离线集成测试（零网络、零真实 ffmpeg，使用内存 stub）。

覆盖：
1. 版本号、可复用线程安全 BiliClient（含 extra_cookies）与多 P _cache_key；
2. 触发/斜杠命令放行/先解析后冷却配额/cmd_watch should_call_llm 修复/_extract_user_question；
3. 全流程 HYBRID（videoshot 零 ffmpeg）+ view_points + pbp + 交付风格 + send_keyframe_image；
4. 视频级缓存（video_cache_ttl_minutes）与 True Single-Flight 并发合并；
5. ASR 本地原文复用 + 并发分块转录（Semaphore=3、真实 segments 时间戳、非 BA 领域隔离）；
6. ffmpeg 路径（brightness + anchor_times）、_fallback_frame_evidence Cookie 透传与 videoshot 兜底；
7. bilibili_watch(question)、bilibili_transcript(URL/cid/磁盘扫描)、bilibili_frame(缓存/region/range/send_to_chat)、/看帧、/bili状态。
"""

from __future__ import annotations

import asyncio
import io
import json
import sys
import tempfile
import threading
import time
import types
from dataclasses import dataclass, field
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

STUB_ROOT = PROJECT_ROOT / "tests" / "stub"
if str(STUB_ROOT) not in sys.path:
    sys.path.insert(0, str(STUB_ROOT))

# 隔离临时插件数据目录，避免污染真实环境
_TMP_DATA_DIR = tempfile.TemporaryDirectory()
_TMP_DATA_ROOT = Path(_TMP_DATA_DIR.name)


def _install_stubs() -> None:
    """在导入 main.py 之前注入轻量内存级 AstrBot / MCP stub。"""
    # astrbot.api.event
    event_mod = types.ModuleType("astrbot.api.event")

    class AstrMessageEvent:
        pass

    class _EventMessageType:
        ALL = "all"

    class _Filter:
        EventMessageType = _EventMessageType

        @staticmethod
        def event_message_type(*_args, **_kwargs):
            return lambda fn: fn

        @staticmethod
        def on_llm_request(*_args, **_kwargs):
            return lambda fn: fn

        @staticmethod
        def command(*_args, **_kwargs):
            return lambda fn: fn

        @staticmethod
        def llm_tool(*_args, **_kwargs):
            return lambda fn: fn

    event_mod.AstrMessageEvent = AstrMessageEvent
    event_mod.filter = _Filter
    sys.modules["astrbot.api.event"] = event_mod

    # astrbot.api.message_components
    mc_mod = types.ModuleType("astrbot.api.message_components")

    @dataclass
    class Plain:
        text: str

    @dataclass
    class Image:
        file: str

        @classmethod
        def fromFileSystem(cls, path: str) -> "Image":
            return cls(file=str(path))

    mc_mod.Plain = Plain
    mc_mod.Image = Image
    sys.modules["astrbot.api.message_components"] = mc_mod

    # astrbot.api.star
    star_mod = types.ModuleType("astrbot.api.star")

    class Context:
        pass

    class Star:
        def __init__(self, context):
            self.context = context

    star_mod.Context = Context
    star_mod.Star = Star
    sys.modules["astrbot.api.star"] = star_mod

    # astrbot.core.*
    for mod_name in (
        "astrbot.core",
        "astrbot.core.agent",
        "astrbot.core.agent.message",
        "astrbot.core.message",
        "astrbot.core.message.message_event_result",
        "astrbot.core.utils",
        "astrbot.core.utils.astrbot_path",
    ):
        sys.modules.setdefault(mod_name, types.ModuleType(mod_name))

    @dataclass
    class TextPart:
        text: str
        is_temp: bool = False

        def mark_as_temp(self) -> "TextPart":
            self.is_temp = True
            return self

    sys.modules["astrbot.core.agent.message"].TextPart = TextPart

    @dataclass
    class MessageChain:
        chain: list = field(default_factory=list)

    sys.modules["astrbot.core.message.message_event_result"].MessageChain = MessageChain
    sys.modules["astrbot.core.utils.astrbot_path"].get_astrbot_plugin_data_path = (
        lambda: str(_TMP_DATA_ROOT)
    )

    # mcp.types stub（若环境未装 mcp）
    if "mcp.types" not in sys.modules:
        try:
            import mcp.types  # noqa: F401
        except Exception:
            mcp_pkg = types.ModuleType("mcp")
            mcp_types = types.ModuleType("mcp.types")

            @dataclass
            class TextContent:
                type: str
                text: str

            @dataclass
            class ImageContent:
                type: str
                data: str
                mimeType: str

            @dataclass
            class CallToolResult:
                content: list = field(default_factory=list)

            mcp_types.TextContent = TextContent
            mcp_types.ImageContent = ImageContent
            mcp_types.CallToolResult = CallToolResult
            mcp_pkg.types = mcp_types
            sys.modules["mcp"] = mcp_pkg
            sys.modules["mcp.types"] = mcp_types


_install_stubs()

import main as plugin_main  # noqa: E402
from core.asr.base import ASRResult  # noqa: E402
from core.client.bili_client import StreamInfo, VideoShot  # noqa: E402
from core.media.sampler import Sample, SamplingResult  # noqa: E402
from core.models import (  # noqa: E402
    CleanedSubtitleParagraph,
    CleanedVideoBundle,
    GatingPlan,
    ProcessingMode,
    RawComment,
    RawSubtitleItem,
    RawVideoMeta,
    SubtitleTrack,
)
from core.perception.transcript_store import TranscriptLine, TranscriptRecord  # noqa: E402


class FakeContext:
    def __init__(self, completion_text: str = "## 📌 核心概览\n测试摘要完成。\n## ⚠️ 不确定项\n局部数字不确定"):
        self.completion_text = completion_text
        self.llm_calls: list[dict] = []

    def register_web_api(self, *_args, **_kwargs):
        return None

    async def get_using_provider_async(self, umo=None):
        ctx = self

        class _Provider:
            provider_config = {"id": "fake-provider"}

            def meta(self):
                return types.SimpleNamespace(id="fake-provider")

            async def text_chat(self, **kwargs):
                ctx.llm_calls.append(kwargs)
                return types.SimpleNamespace(completion_text=ctx.completion_text)

        return _Provider()

    async def llm_generate(self, **kwargs):
        self.llm_calls.append(kwargs)
        return types.SimpleNamespace(completion_text=self.completion_text)


class FakeEvent:
    def __init__(
        self,
        message_str: str = "",
        umo: str = "group:100",
        sender_id: str = "u1",
        is_at: bool = True,
        is_admin: bool = False,
    ):
        self.message_str = message_str
        self.unified_msg_origin = umo
        self._sender_id = sender_id
        self.is_at_or_wake_command = is_at
        self._is_admin = is_admin
        self.sent: list = []
        self.stopped = False
        self.call_llm_flags: list[bool] = []

    def get_sender_id(self) -> str:
        return self._sender_id

    def is_admin(self) -> bool:
        return self._is_admin

    async def send(self, chain):
        self.sent.append(chain)

    def stop_event(self):
        self.stopped = True

    def should_call_llm(self, flag: bool):
        self.call_llm_flags.append(bool(flag))

    def plain_result(self, text: str) -> str:
        return text


class FakeFuncTool:
    def __init__(self, names: list[str]):
        self.names = list(names)

    def remove_tool(self, name: str):
        if name in self.names:
            self.names.remove(name)


class FakeReq:
    def __init__(self, prompt: str = ""):
        self.prompt = prompt
        self.extra_user_content_parts: list = []
        self.func_tool = FakeFuncTool(["bilibili_watch", "bilibili_frame", "bilibili_transcript"])


def _make_plugin(config: dict | None = None, completion_text: str | None = None) -> tuple[plugin_main.BilibiliWatchPlugin, FakeContext]:
    ctx = FakeContext(
        completion_text=completion_text
        or "## 📌 核心概览\n测试摘要完成。\n## ⚠️ 不确定项\n局部数字不确定"
    )
    cfg = {
        "ack_enabled": False,
        "cooldown_seconds": 15,
        "user_daily_quota": 5,
        "quota_exempt_admins": False,
    }
    if config:
        cfg.update(config)
    plugin = plugin_main.BilibiliWatchPlugin(ctx, cfg)
    return plugin, ctx


def _make_sprite_bytes(cols: int = 3, rows: int = 2, w: int = 160, h: int = 90) -> bytes:
    from PIL import Image, ImageDraw

    img = Image.new("RGB", (cols * w, rows * h), (20, 40, 80))
    draw = ImageDraw.Draw(img)
    for r in range(rows):
        for c in range(cols):
            x0, y0 = c * w, r * h
            color = (40 + c * 60, 80 + r * 70, 140)
            draw.rectangle([x0 + 4, y0 + 4, x0 + w - 4, y0 + h - 4], fill=color, outline=(255, 255, 255), width=3)
            draw.line([x0 + 10, y0 + 10, x0 + w - 10, y0 + h - 10], fill=(255, 220, 40), width=4)
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=90)
    return buf.getvalue()


def _make_non_blank_jpg(path: Path, size: tuple[int, int] = (320, 180)) -> Path:
    from PIL import Image, ImageDraw

    path.parent.mkdir(parents=True, exist_ok=True)
    img = Image.new("RGB", size, (30, 50, 90))
    draw = ImageDraw.Draw(img)
    draw.rectangle([10, 10, size[0] - 10, size[1] - 10], outline=(240, 200, 50), width=4)
    draw.rectangle([40, 30, size[0] - 40, size[1] - 30], fill=(180, 90, 60))
    img.save(path, format="JPEG", quality=90)
    return path


def test_version_client_reuse_and_cache_key():
    print(">>> [集成 1] 版本号 1.2.0、可复用 BiliClient 与多 P cache_key...")
    assert plugin_main.PLUGIN_VERSION == "1.2.0"
    plugin, _ = _make_plugin({"sessdata": "cfg_sess"})
    try:
        plugin._cred_manager.clear()
        c1 = plugin._get_bili_client()
        c2 = plugin._get_bili_client()
        assert c1 is c2, "凭据未变更时应复用同一 BiliClient 实例"
        assert "SESSDATA=cfg_sess" in c1.media_headers().get("Cookie", "")

        plugin._cred_manager.save({"sessdata": "qr_sess", "bili_jct": "jct123", "dedeuserid": "9988"})
        c3 = plugin._get_bili_client()
        assert c3 is not c1, "凭据变更后应自动重建 BiliClient"
        cookie = c3.media_headers().get("Cookie", "")
        assert "SESSDATA=qr_sess" in cookie and "bili_jct=jct123" in cookie and "DedeUserID=9988" in cookie

        meta = RawVideoMeta(
            bvid="BV1MultiPart", aid=1, cid=45678, title="t", desc="", up_name="u", up_uid=1, duration=100, pubdate=0
        )
        assert plugin._cache_key(meta) == "BV1MultiPart_45678"
    finally:
        plugin._cred_manager.clear()
        asyncio.run(plugin.terminate())
    print("  -> 版本号、BiliClient 复用/热切换与多 P cache_key 通过")


def test_triggers_cooldown_quota_and_cmd_watch():
    print(">>> [集成 2] 触发去重、先解析后冷却配额、_extract_user_question 与 /看视频 修复...")
    plugin, _ = _make_plugin({"user_daily_quota": 2, "cooldown_seconds": 60})

    async def _run():
        assert plugin._extract_user_question("/看视频 https://www.bilibili.com/video/BV1AbCdEfGh1 02:30讲了什么？", "BV1AbCdEfGh1") == "02:30讲了什么？"
        assert plugin._extract_user_question("/看视频BV1AbCdEfGh1", "BV1AbCdEfGh1") == ""
        assert plugin._extract_user_question("/看视频https://b23.tv/abc", "BV1AbCdEfGh1") == ""
        assert plugin._extract_user_question("/bwatch BV1AbCdEfGh1", "BV1AbCdEfGh1") == ""
        assert plugin._extract_user_question("https://b23.tv/abc", "BV1AbCdEfGh1") == ""

        # 1. 斜杠指令与无前导斜杠的插件指令均直接放行，不触发冷却、不扣配额
        for cmd_text in (
            "/看视频 BV1AbCdEfGh1 看看跑分",
            "看视频 BV1AbCdEfGh1 看看跑分",
            "bwatch BV1AbCdEfGh1",
            "看帧 01:20 top",
            "bili状态",
        ):
            ev_cmd = FakeEvent(cmd_text, umo="g:1", sender_id="u1")
            await plugin.on_message_detect(ev_cmd)
            assert "g:1" not in plugin._pending_triggers, f"指令不应被 on_message_detect 抢占: {cmd_text}"
            assert "g:1" not in plugin._cooldown
            assert not plugin._user_quota

        # 2. 无链接闲聊不消耗冷却也不扣配额
        ev_chat = FakeEvent("今天中午吃什么呀？", umo="g:1", sender_id="u1")
        await plugin.on_message_detect(ev_chat)
        assert "g:1" not in plugin._cooldown
        assert not plugin._user_quota

        # 3. 紧接着发有效链接可以立即命中并提取 question
        ev_link = FakeEvent("帮我看看 https://www.bilibili.com/video/BV1AbCdEfGh1 02:30的跑分对比", umo="g:1", sender_id="u1")
        await plugin.on_message_detect(ev_link)
        assert plugin._pending_triggers["g:1"]["ref"] == "BV1AbCdEfGh1"
        assert "02:30的跑分对比" in plugin._pending_triggers["g:1"]["question"]

        # 4. cmd_watch 错误分支不调用 should_call_llm(True)
        ev_bad = FakeEvent("/看视频 没有链接", umo="g:2", sender_id="u2")
        bad_msgs = [m async for m in plugin.cmd_watch(ev_bad)]
        assert bad_msgs and "用法" in bad_msgs[0]
        assert not ev_bad.call_llm_flags, "无效用法分支不应调用 should_call_llm(True)"

        # 5. cmd_watch 成功分支登记 trigger 并调用 should_call_llm(True)
        ev_ok = FakeEvent("/看视频 BV1AbCdEfGh2 01:20讲了啥", umo="g:2", sender_id="u2")
        ok_msgs = [m async for m in plugin.cmd_watch(ev_ok)]
        assert not ok_msgs
        assert ev_ok.call_llm_flags == [True], "cmd_watch 成功分支应调用 should_call_llm(True)"
        assert plugin._pending_triggers["g:2"]["ref"] == "BV1AbCdEfGh2"
        assert plugin._pending_triggers["g:2"]["question"] == "01:20讲了啥"

        # 6. 已有 pending 时再次 /看视频 返回繁忙且不调用 should_call_llm(True)
        ev_busy = FakeEvent("/看视频 BV1AbCdEfGh3", umo="g:2", sender_id="u2")
        busy_msgs = [m async for m in plugin.cmd_watch(ev_busy)]
        assert busy_msgs and "正在看视频" in busy_msgs[0]
        assert not ev_busy.call_llm_flags

        # 7. 配额用完分支不调用 should_call_llm(True)
        plugin.cfg.user_daily_quota = 1
        plugin.cfg.cooldown_seconds = 0
        plugin._pending_triggers.clear()
        ev_q1 = FakeEvent("/看视频 BV1AbCdEfGh4", umo="g:3", sender_id="u3")
        _ = [m async for m in plugin.cmd_watch(ev_q1)]
        assert ev_q1.call_llm_flags == [True]
        plugin._pending_triggers.clear()
        ev_q2 = FakeEvent("/看视频 BV1AbCdEfGh5", umo="g:3", sender_id="u3")
        q2_msgs = [m async for m in plugin.cmd_watch(ev_q2)]
        assert q2_msgs and "用完" in q2_msgs[0]
        assert not ev_q2.call_llm_flags, "配额耗尽分支不应调用 should_call_llm(True)"

    try:
        asyncio.run(_run())
    finally:
        asyncio.run(plugin.terminate())
    print("  -> 触发去重、冷却配额顺序与 cmd_watch 修复全部通过")


def test_hybrid_videoshot_pipeline_and_delivery():
    print(">>> [集成 3] HYBRID（videoshot 零 ffmpeg）全流程、多交付风格与附带关键帧图...")
    plugin, ctx = _make_plugin(
        {
            "delivery_style": "persona",
            "hybrid_visual_enabled": True,
            "send_keyframe_image": True,
            "video_cache_ttl_minutes": 30,
        }
    )
    sprite_bytes = _make_sprite_bytes()

    class FakeClient:
        def __init__(self):
            self.stream_called = 0
            self.videoshot_called = 0

        def resolve_ref(self, text):
            return "BV1HybridFlow"

        def get_video_meta(self, ref):
            return RawVideoMeta(
                bvid="BV1HybridFlow",
                aid=777,
                cid=8888,
                title="Python 异步框架代码评测与跑分对比",
                desc="00:00 开场\n01:00 核心代码演示\n02:30 跑分数据对比",
                up_name="代码评测官",
                up_uid=10,
                duration=240,
                pubdate=1700000000,
                page=1,
                page_count=2,
                tname="科技",
                tags=["编程", "评测"],
                pages=[
                    {"page": 1, "part": "代码评测", "duration": 240},
                    {"page": 2, "part": "压力测试", "duration": 180},
                ],
            )

        def get_danmaku(self, cid):
            return []

        def get_comments(self, aid, limit=40):
            return [RawComment(uname="观众A", content="这组吞吐量对比太清晰了", like=30)]

        def get_player_extras(self, bvid, cid):
            subs = [
                RawSubtitleItem(start=float(i * 8), end=float(i * 8 + 7), content=f"第{i}段详细对比异步协程吞吐量与内存占用数据结果。")
                for i in range(20)
            ]
            vps = [{"from": 60.0, "to": 150.0, "content": "官方核心代码章节"}]
            return SubtitleTrack(items=subs, source="official", lang="zh-Hans"), vps

        def get_pbp(self, cid):
            return {"step_sec": 20, "events": {"default": [0.2, 0.3, 1.0, 0.2, 0.2, 0.9, 0.2, 0.2, 0.1, 0.1]}}

        def get_videoshot(self, bvid, cid):
            self.videoshot_called += 1
            return VideoShot(
                images=["https://i0.hdslb.com/bfs/videoshot/mock.jpg"],
                index=[10, 40, 80, 120, 150, 200],
                img_x_len=3,
                img_y_len=2,
                img_x_size=160,
                img_y_size=90,
            )

        def request_raw(self, url):
            return sprite_bytes

        def get_stream_info(self, bvid, cid):
            self.stream_called += 1
            return StreamInfo()

        def media_headers(self):
            return {"Referer": "https://www.bilibili.com/", "Cookie": "SESSDATA=abc"}

    fake_client = FakeClient()
    plugin._get_bili_client = lambda: fake_client

    async def _run():
        ev = FakeEvent("帮我看 BV1HybridFlow 02:30跑分结论是什么？", umo="g:hybrid")
        plugin._pending_triggers["g:hybrid"] = {
            "ref": "BV1HybridFlow",
            "question": "02:30跑分结论是什么？",
        }
        req = FakeReq("原始用户消息")
        await plugin.on_llm_request_hook(ev, req)

        assert fake_client.videoshot_called == 1, "HYBRID 模式应调用 videoshot"
        assert fake_client.stream_called == 0, "videoshot 命中时不应拉视频流/ffmpeg"
        assert ctx.llm_calls, "应调用子代理"
        sub_call = ctx.llm_calls[0]
        assert "【用户重点提问】" in sub_call["prompt"]
        assert "分P目录：" in sub_call["prompt"]
        assert "图文混合" in sub_call["system_prompt"]
        assert sub_call.get("image_urls"), "HYBRID 应向子代理传入雪碧图联表"

        # 主模型交付注入 persona 风格 + 不确定项工具提示 + 抑制 bilibili_watch
        assert len(req.extra_user_content_parts) == 1
        delivered = req.extra_user_content_parts[0].text
        assert "人设" in delivered
        assert "bilibili_frame" in delivered and "bilibili_transcript" in delivered
        assert "bilibili_watch" not in req.func_tool.names

        # send_keyframe_image=True 发送场景图
        assert any(
            any(getattr(comp, "file", "").endswith(".jpg") for comp in msg.chain)
            for msg in ev.sent
        ), "send_keyframe_image=True 应发送关键帧联表图"

        # 原文已按 {bvid}_{cid}.json 落盘且 SessionStore 记录了 frame_paths
        assert plugin._transcripts.has("BV1HybridFlow", cid=8888)
        sess_rec = plugin._session_store.get("g:hybrid", "BV1HybridFlow")
        assert sess_rec is not None and sess_rec.frame_paths

    try:
        asyncio.run(_run())
    finally:
        asyncio.run(plugin.terminate())
    print("  -> HYBRID 雪碧图零 ffmpeg 流程、人设交付、工具提示与自动附帧均通过")


def test_video_cache_and_single_flight():
    print(">>> [集成 4] 视频级缓存与 True Single-Flight 并发合并...")
    plugin, _ = _make_plugin({"video_cache_ttl_minutes": 30})
    exec_count = 0

    class FakeClient:
        def get_video_meta(self, ref):
            return RawVideoMeta(
                bvid="BV1FlightTest", aid=1, cid=999, title="并发测试视频", desc="", up_name="UP", up_uid=1, duration=120, pubdate=0
            )

    plugin._get_bili_client = lambda: FakeClient()

    async def fake_execute(job, client, meta, event, question=""):
        nonlocal exec_count
        exec_count += 1
        await asyncio.sleep(0.05)
        bundle = CleanedVideoBundle(
            meta=meta, clean_desc="", timestamps_outline=[], subtitles=[],
            pinned_comment=None, curated_comments=[], high_energy_points=[],
        )
        return f"摘要#{exec_count} q={question}", bundle, []

    plugin._execute_video_pipeline = fake_execute

    async def _run():
        ev = FakeEvent(umo="g:sf")
        j1 = plugin_main.ActiveJob(started=time.monotonic(), stage="init")
        j2 = plugin_main.ActiveJob(started=time.monotonic(), stage="init")
        r1, r2 = await asyncio.gather(
            plugin._process_video_pipeline(j1, "BV1FlightTest", ev, question="同一问题"),
            plugin._process_video_pipeline(j2, "BV1FlightTest", ev, question="同一问题"),
        )
        assert exec_count == 1, f"同视频并发应合并为 1 次执行，实际 {exec_count}"
        assert r1[0] == r2[0] == "摘要#1 q=同一问题"

        # 命中视频级缓存，仍保持 1 次执行
        j3 = plugin_main.ActiveJob(started=time.monotonic(), stage="init")
        r3 = await plugin._process_video_pipeline(j3, "BV1FlightTest", ev, question="同一问题")
        assert exec_count == 1 and r3[0] == "摘要#1 q=同一问题"

        # 不同 question 不复用旧结果
        j4 = plugin_main.ActiveJob(started=time.monotonic(), stage="init")
        r4 = await plugin._process_video_pipeline(j4, "BV1FlightTest", ev, question="另一个问题")
        assert exec_count == 2 and r4[0] == "摘要#2 q=另一个问题"

        # ttl=0 禁用缓存
        plugin.cfg.video_cache_ttl_minutes = 0
        j5 = plugin_main.ActiveJob(started=time.monotonic(), stage="init")
        r5 = await plugin._process_video_pipeline(j5, "BV1FlightTest", ev, question="另一个问题")
        assert exec_count == 3 and r5[0] == "摘要#3 q=另一个问题"

        # leader 被 cancel 时 follower 必须立即收到 CancelledError，不能死等
        started_event = asyncio.Event()

        async def slow_execute(job, client, meta, event, question=""):
            started_event.set()
            await asyncio.sleep(5.0)
            return "never", None, []

        plugin._execute_video_pipeline = slow_execute
        j_lead = plugin_main.ActiveJob(started=time.monotonic(), stage="init")
        j_follow = plugin_main.ActiveJob(started=time.monotonic(), stage="init")
        t_lead = asyncio.create_task(
            plugin._process_video_pipeline(j_lead, "BV1FlightTest", ev, question="取消测试")
        )
        await started_event.wait()
        t_follow = asyncio.create_task(
            plugin._process_video_pipeline(j_follow, "BV1FlightTest", ev, question="取消测试")
        )
        await asyncio.sleep(0.02)
        t_lead.cancel()
        cancelled_ok = False
        try:
            await asyncio.wait_for(t_follow, timeout=1.0)
        except asyncio.CancelledError:
            cancelled_ok = True
        try:
            await t_lead
        except asyncio.CancelledError:
            pass
        assert cancelled_ok, "Single-Flight leader 取消后 follower 应立即退出而非挂死"
        assert not plugin._inflight, "Single-Flight 结束后应清理 _inflight"

    try:
        asyncio.run(_run())
    finally:
        asyncio.run(plugin.terminate())
    print("  -> Single-Flight 合并、TTL 缓存命中与 ttl=0 禁用全部通过")


def test_asr_cache_reuse_and_concurrent_segments():
    print(">>> [集成 5] ASR 本地原文复用 + 并发分块转录（segments 时间戳 + 领域隔离）...")
    plugin, _ = _make_plugin({"asr_provider": "siliconflow", "asr_chunk_seconds": 300, "asr_max_seconds": 900})

    # 5A: 并发分块 ASR（3 块，测试并发 > 1、顺序保真、真实 segments、非 BA 领域隔离）
    lock = threading.Lock()
    active = 0
    peak_active = 0

    class FakeASR:
        def transcribe(self, audio_bytes, audio_format="mp3", language="auto", timeout=120):
            nonlocal active, peak_active
            idx = int(audio_bytes.decode("utf-8"))
            with lock:
                active += 1
                peak_active = max(peak_active, active)
            # 故意让靠前的块更慢，验证最终输出依然严格按 offset 排序
            time.sleep(0.06 if idx == 0 else 0.02)
            with lock:
                active -= 1
            return ASRResult(
                text=f"块{idx}大招充能测试",
                segments=[(1.5, 4.0, f"块{idx}雷电将军大招充能循环")],
            )

    class FakeMedia:
        def extract_asr_audio(self, url, out_path, *_args, **_kwargs):
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_bytes(b"full")
            return True

        def slice_audio(self, _src, out_path, start_seconds, _dur):
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_bytes(str(int(start_seconds)).encode("utf-8"))
            return True

    plugin._get_asr_engine = lambda: FakeASR()
    plugin._media_extractor = FakeMedia()

    async def _run():
        meta = RawVideoMeta(
            bvid="BV1GenshinASR", aid=1, cid=5555,
            title="原神 4.8 雷电将军深渊评测", desc="", up_name="UP", up_uid=1,
            duration=700, pubdate=0, tags=["原神", "评测"],
        )
        job = plugin_main.ActiveJob(started=time.monotonic(), stage="asr")
        track = await plugin._run_asr(job, meta, StreamInfo(audio_url="https://cdn.example/a.m4s"))
        assert track.ok and len(track.items) == 3, track
        assert peak_active >= 2, f"ASR 分块应并发执行，峰值并发={peak_active}"
        assert [it.start for it in track.items] == [1.5, 301.5, 601.5], [it.start for it in track.items]
        assert all("大招充能" in it.content and "EX技能充能" not in it.content for it in track.items), track.items

        # 5B: 本地 TranscriptStore 命中时直接复用，跳过付费 ASR
        plugin._transcripts.save(
            TranscriptRecord(
                bvid="BV1CachedASR",
                cid=6666,
                title="已缓存视频",
                source="asr",
                trust="ok",
                duration=120,
                lines=[TranscriptLine(0.0, 5.0, "这是本地缓存的真实原话")],
            ),
            cid=6666,
        )
        asr_invoked = 0

        async def _fail_if_asr(*_args, **_kwargs):
            nonlocal asr_invoked
            asr_invoked += 1
            return SubtitleTrack()

        plugin._run_asr = _fail_if_asr

        class _ClientNoSub:
            def get_danmaku(self, cid):
                return []

            def get_comments(self, aid, limit=40):
                return []

            def get_player_extras(self, bvid, cid):
                return SubtitleTrack(), []

            def get_pbp(self, cid):
                return {}

            def get_videoshot(self, bvid, cid):
                return None

            def get_stream_info(self, bvid, cid):
                return StreamInfo()

            def media_headers(self):
                return {}

        cached_meta = RawVideoMeta(
            bvid="BV1CachedASR", aid=2, cid=6666,
            title="纯口播分享", desc="00:00 开场\n01:00 结尾",
            up_name="UP", up_uid=1, duration=120, pubdate=0,
        )
        _digest, bundle, _imgs = await plugin._execute_video_pipeline(
            job, _ClientNoSub(), cached_meta, FakeEvent(umo="g:asr")
        )
        assert asr_invoked == 0, "命中 TranscriptStore 非可疑缓存时不应再调 ASR"
        assert any("本地缓存的真实原话" in p.text for p in bundle.subtitles)

    try:
        asyncio.run(_run())
    finally:
        asyncio.run(plugin.terminate())
    print("  -> 并发分块 ASR、segments 时间戳、非 BA 隔离与本地原文复用全部通过")


def test_ffmpeg_anchors_fallback_cookie_and_videoshot_rescue():
    print(">>> [集成 6] ffmpeg 选点参数（brightness/anchor_times）与兜底 Cookie/雪碧图降级...")
    plugin, _ = _make_plugin()
    sprite_bytes = _make_sprite_bytes()

    captured_select: dict = {}
    orig_select = plugin_main.select_scene_times
    orig_sample = plugin_main.sample_stream

    def fake_sample_stream(_url, _dur, workdir, *_args, **_kwargs):
        thumbs = []
        for i in range(4):
            p = _make_non_blank_jpg(Path(workdir) / "thumbs" / f"{i + 1:05d}.jpg")
            thumbs.append(Sample(index=i + 1, time=float(i * 15 + 5), thumb=p))
        return SamplingResult(thumbs=thumbs, huds=[], thumb_fps=0.1, duration=80.0)

    def spy_select(times, scores, target, duration, *args, **kwargs):
        captured_select["brightness"] = kwargs.get("brightness")
        captured_select["anchor_times"] = kwargs.get("anchor_times")
        return orig_select(times, scores, target, duration, *args, **kwargs)

    plugin_main.sample_stream = fake_sample_stream
    plugin_main.select_scene_times = spy_select

    extracted_cookies: list[str] = []

    class FakeMedia:
        def get_ffmpeg_exe(self):
            return "ffmpeg"

        def extract_frames(self, url, timestamps, out_dir, height=480, referer="", user_agent="", cookie=""):
            extracted_cookies.append(cookie)
            return []  # 模拟逐点截帧也失败，触发最终 videoshot 降级

    plugin._media_extractor = FakeMedia()

    class FakeClient:
        def media_headers(self):
            return {"Referer": "https://www.bilibili.com/", "User-Agent": "UA", "Cookie": "SESSDATA=secret_ck"}

        def get_stream_info(self, bvid, cid):
            return StreamInfo(video_url="https://cdn.example/v.m4s", width=1920, height=1080)

        def get_videoshot(self, bvid, cid):
            return VideoShot(
                images=["https://i0.hdslb.com/bfs/videoshot/rescue.jpg"],
                index=[10, 25, 40, 55, 70, 80],
                img_x_len=3,
                img_y_len=2,
                img_x_size=160,
                img_y_size=90,
            )

        def request_raw(self, url):
            return sprite_bytes

    async def _run():
        meta = RawVideoMeta(
            bvid="BV1FfmpegPath", aid=1, cid=1234, title="t", desc="", up_name="u", up_uid=1, duration=80, pubdate=0
        )
        plan = GatingPlan(
            mode=ProcessingMode.VISUAL_MEME,
            reason="visual",
            need_frames=True,
            target_frame_count=4,
            target_frame_timestamps=[10.0, 30.0, 50.0],
            anchor_timestamps=[20.0, 50.0],
        )
        job = plugin_main.ActiveJob(started=time.monotonic(), stage="frames")
        ev, imgs = await plugin._collect_frame_evidence(job, FakeClient(), meta, plan)
        assert ev is not None and imgs
        assert captured_select["brightness"] is not None and len(captured_select["brightness"]) == 4
        assert captured_select["anchor_times"] == [20.0, 50.0]
        assert "BV1FfmpegPath_1234" in imgs[0], f"帧目录应按 bvid_cid 隔离: {imgs[0]}"

        # 测试 _fallback_frame_evidence Cookie 透传 + videoshot 最终兜底
        workdir = plugin_main.PLUGIN_DATA_DIR / "frames" / plugin._cache_key(meta)
        fb_ev, fb_imgs = await plugin._fallback_frame_evidence(
            FakeClient(), workdir, meta, plan, StreamInfo(video_url="https://cdn.example/v.m4s"), FakeClient().media_headers()
        )
        assert extracted_cookies == ["SESSDATA=secret_ck"], f"Cookie 未透传给 extract_frames: {extracted_cookies}"
        assert fb_ev is not None and fb_imgs and "雪碧图" in fb_ev.sample_note

    try:
        asyncio.run(_run())
    finally:
        plugin_main.sample_stream = orig_sample
        plugin_main.select_scene_times = orig_select
        asyncio.run(plugin.terminate())
    print("  -> brightness/anchor_times 传入、Cookie 修复与雪碧图最终兜底均通过")


def test_tools_and_commands():
    print(">>> [集成 7] bilibili_watch / bilibili_transcript / bilibili_frame / /看帧 / /bili状态...")
    plugin, _ = _make_plugin({"delivery_style": "brief", "hybrid_visual_enabled": True})

    meta = RawVideoMeta(
        bvid="BV1ToolsDemo", aid=11, cid=2222, title="工具测试视频", desc="", up_name="UP", up_uid=1, duration=120, pubdate=0
    )
    bundle = CleanedVideoBundle(
        meta=meta, clean_desc="", timestamps_outline=[], subtitles=[],
        pinned_comment=None, curated_comments=[], high_energy_points=[], gameplay=False,
    )
    plugin._session_store.put("g:tools", bundle, "测试摘要")

    # 准备本地采样缓存帧（thumbs/00003.jpg -> 0.5 fps -> t=4.0s）
    workdir = plugin_main.PLUGIN_DATA_DIR / "frames" / plugin._cache_key(meta)
    thumb_dir = workdir / "thumbs"
    for i in range(5):
        _make_non_blank_jpg(thumb_dir / f"{i + 1:05d}.jpg")
    (workdir / "sample_meta.json").write_text(
        json.dumps({"duration": 120, "thumb_fps": 0.5}), encoding="utf-8"
    )

    # 准备分 P 原文缓存
    plugin._transcripts.save(
        TranscriptRecord(
            bvid="BV1ToolsDemo",
            cid=2222,
            title="工具测试视频",
            source="official",
            trust="official",
            duration=120,
            lines=[
                TranscriptLine(0.0, 5.0, "开场讲解参数配置"),
                TranscriptLine(30.0, 35.0, "这里给出最终对比结论"),
            ],
        ),
        cid=2222,
    )

    stream_calls = 0
    range_calls: list[tuple] = []

    class FakeClient:
        def resolve_ref(self, text):
            return "BV1ToolsDemo"

        def get_stream_info(self, bvid, cid):
            nonlocal stream_calls
            stream_calls += 1
            return StreamInfo(video_url="https://cdn.example/v.m4s", width=1920, height=1080)

        def media_headers(self):
            return {"Referer": "https://www.bilibili.com/", "User-Agent": "UA", "Cookie": "SESSDATA=ok"}

    class FakeMedia:
        def get_ffmpeg_exe(self):
            return "ffmpeg"

        def extract_frames(self, url, timestamps, out_dir, height=1080, *_args, **_kwargs):
            out = []
            for idx, ts in enumerate(timestamps, start=1):
                p = _make_non_blank_jpg(Path(out_dir) / f"f_{idx}_{int(ts)}.jpg", (400, 240))
                out.append((p, ts))
            return out

        def extract_frame_range(self, url, start, end, count, out_dir, height=720, *_args, **_kwargs):
            range_calls.append((start, end, count))
            return [
                (_make_non_blank_jpg(Path(out_dir) / f"r_{i}.jpg", (320, 180)), start + i * 2.0)
                for i in range(count)
            ]

    plugin._get_bili_client = lambda: FakeClient()
    plugin._media_extractor = FakeMedia()

    captured_watch_q: list[str] = []

    async def fake_pipeline(job, ref, event, question=""):
        captured_watch_q.append(question)
        return "watch摘要", bundle, []

    plugin._process_video_pipeline = fake_pipeline

    async def _run():
        ev = FakeEvent(umo="g:tools")

        # 1. bilibili_watch 透传 question
        w_res = await plugin.tool_watch(ev, "https://www.bilibili.com/video/BV1ToolsDemo", question="对比结论是什么")
        assert "watch摘要" in w_res and captured_watch_q == ["对比结论是什么"]

        # 2. bilibili_transcript: 传完整 URL 命中 cid 缓存；清空会话后仍可通过磁盘扫描命中 {bvid}_{cid}.json
        t_res = await plugin.tool_transcript(ev, keyword="对比结论", bvid="https://www.bilibili.com/video/BV1ToolsDemo")
        assert "最终对比结论" in t_res
        plugin._session_store._records.clear()
        t_res_disk = await plugin.tool_transcript(ev, keyword="参数配置", bvid="BV1ToolsDemo")
        assert "开场讲解参数配置" in t_res_disk
        plugin._session_store.put("g:tools", bundle, "测试摘要")

        # 3. bilibili_frame: 非游戏 region="auto" -> "none" 且命中本地缓存（零拉流）
        f_cached = await plugin.tool_frame(ev, time_point="00:04", region="auto", send_to_chat=False)
        assert stream_calls == 0, f"命中本地缓存不应拉流，实际调用 {stream_calls} 次"
        assert len([c for c in f_cached.content if getattr(c, "type", "") == "image"]) == 1

        # 4. bilibili_frame: 指定 region="top" + send_to_chat=True -> 1080P 抽帧 + 顶部放大 + 发聊天
        f_top = await plugin.tool_frame(ev, time_point="00:20", region="top", send_to_chat=True)
        assert stream_calls == 1
        assert len([c for c in f_top.content if getattr(c, "type", "") == "image"]) == 2
        assert ev.sent, "send_to_chat=True 应发送图片到聊天"

        # 5. bilibili_frame: 区间连拍 end_time -> extract_frame_range + 联表
        f_range = await plugin.tool_frame(ev, time_point="00:10", end_time="00:16", send_to_chat=False)
        assert range_calls and range_calls[0][:2] == (10.0, 16.0)
        assert any("连续截取" in getattr(c, "text", "") for c in f_range.content)

        # 6. /看帧 指令直接发送图片与局部放大到聊天
        ev_cmd_frame = FakeEvent("/看帧 00:15 top", umo="g:tools")
        msgs = [m async for m in plugin.cmd_frame(ev_cmd_frame)]
        assert not msgs
        assert ev_cmd_frame.sent
        imgs_sent = [c for c in ev_cmd_frame.sent[0].chain if getattr(c, "file", "")]
        assert len(imgs_sent) == 2, f"/看帧带 top 区域应发送整帧+局部放大共2图，实际 {len(imgs_sent)}"

        # 7. /bili状态 展示交付风格与图文混合看图状态
        status_msgs = [m async for m in plugin.cmd_status(ev)]
        assert status_msgs
        assert "交付风格" in status_msgs[0] and "brief" in status_msgs[0]
        assert "图文混合看图" in status_msgs[0] and "已启用" in status_msgs[0]

    try:
        asyncio.run(_run())
    finally:
        asyncio.run(plugin.terminate())
    print("  -> 工具升级、/看帧 与 /bili状态 全部通过")


def run_all_tests():
    print("=" * 56)
    print("开始执行 main.py 端到端离线集成验证...")
    print("=" * 56)
    test_version_client_reuse_and_cache_key()
    test_triggers_cooldown_quota_and_cmd_watch()
    test_hybrid_videoshot_pipeline_and_delivery()
    test_video_cache_and_single_flight()
    test_asr_cache_reuse_and_concurrent_segments()
    test_ffmpeg_anchors_fallback_cookie_and_videoshot_rescue()
    test_tools_and_commands()
    print("=" * 56)
    print("[PASS] All 7 main.py integration test groups passed!")
    print("=" * 56)


if __name__ == "__main__":
    try:
        run_all_tests()
    finally:
        _TMP_DATA_DIR.cleanup()
