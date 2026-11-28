"""Partition 6 (`core/bot/*` + 瘦身 `main.py`) 离线端到端集成测试。

全离线运行（零网络、零真实 ffmpeg），使用内存 AstrBot/MCP stub + PIL 合成图：
1. `extract_user_question`（带/不带斜杠、CJK 安全前瞻、URL/BV/av 剥离、过短过滤）；
2. `triggers.py`：等待安抚与系统指令白名单、先解析后冷却配额、命令不重复扣配额、
   `handle_llm_request`（临时上下文注入/回退、摘除 `bilibili_watch`、附带关键帧、追问对比注入）；
3. `commands.py`：`/看视频` 仅成功时 `should_call_llm(True)`、`/看帧` 1080P+裁切发群、
   `/看主页` UID+昵称搜索、`/bili登录`/`/bili注销` 管理员校验、`/bili状态` 含 Cookie 刷新提示；
4. `tools.py`：`bilibili_watch`、`bilibili_transcript`（多 P cid / `find_any` / `get_video_meta` / suspect 拦截）、
   `bilibili_frame`（本地缓存命中 / `SHARP_1080P30` 裁切 / `extract_frame_range` 联表 / `send_to_chat`）、
   新增 `bilibili_up`（UID/空间链接、单命中昵称、多命中消歧清单、空结果）；
5. 仓库架构审计：`main.py` 行数 < 350、`PLUGIN_VERSION == "2.0.0"`、全局零 `import logging`、
   全局零 legacy 包（`core.{client,cleaner,gating,media,perception,asr,auth}`）导入！
"""

from __future__ import annotations

import ast
import asyncio
import sys
import tempfile
import time
import types
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace

from PIL import Image as PILImage

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

STUB_ROOT = PROJECT_ROOT / "tests" / "stub"
if str(STUB_ROOT) not in sys.path:
    sys.path.insert(0, str(STUB_ROOT))

_TMP_DATA_DIR = tempfile.TemporaryDirectory()
_TMP_DATA_ROOT = Path(_TMP_DATA_DIR.name)


def _install_stubs() -> None:
    """在导入 main.py 之前注入轻量内存级 AstrBot / MCP stub。"""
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

    star_mod = types.ModuleType("astrbot.api.star")

    class Context:
        pass

    class Star:
        def __init__(self, context):
            self.context = context

    star_mod.Context = Context
    star_mod.Star = Star
    sys.modules["astrbot.api.star"] = star_mod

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
from core.bot.triggers import extract_user_question, inject_temp_context, suppress_watch_tool  # noqa: E402
from core.engine.guard import ActiveJob  # noqa: E402
from core.engine.orchestrator import PipelineResult  # noqa: E402
from core.engine.transcript import TranscriptLine, TranscriptRecord  # noqa: E402
from core.models import (  # noqa: E402
    CleanedSubtitleParagraph,
    CleanedVideoBundle,
    ContentCategory,
    GatingPlan,
    ProcessingMode,
    RawVideoMeta,
    StreamInfo,
    StreamPurpose,
)


class FakeContext:
    def __init__(self):
        self.registered_routes: list[str] = []

    def register_web_api(self, route, handler, methods, desc):
        self.registered_routes.append(route)

    async def get_using_provider_async(self, umo=None):
        return SimpleNamespace(provider_config={"id": "fake-global"}, model_name="fake-vlm")


class FakeEvent:
    def __init__(
        self,
        text: str = "",
        umo: str = "group:1001",
        sender_id: str = "user-1",
        *,
        wake: bool = True,
        admin: bool = False,
        raw_message=None,
    ):
        self.message_str = text
        self.unified_msg_origin = umo
        self._sender_id = sender_id
        self.is_at_or_wake_command = wake
        self._admin = admin
        self.raw_message = raw_message
        self.message_obj = SimpleNamespace(message=[])
        self.sent: list = []
        self.stopped = False
        self.call_llm_flag = False

    def get_sender_id(self) -> str:
        return self._sender_id

    def is_admin(self) -> bool:
        return self._admin

    async def send(self, chain) -> None:
        self.sent.append(chain)

    def stop_event(self) -> None:
        self.stopped = True

    def should_call_llm(self, val: bool) -> None:
        self.call_llm_flag = bool(val)

    def plain_result(self, text: str) -> str:
        return text


class FakeToolMgr:
    def __init__(self, names: list[str]):
        self.names = list(names)

    def remove_tool(self, name: str) -> None:
        self.names = [n for n in self.names if n != name]


def _make_sample_jpg(path: Path, size=(640, 360), color=(40, 120, 200)) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    PILImage.new("RGB", size, color).save(path, format="JPEG")
    return path


def _make_bundle(bvid="BV14KWC6hE9y", cid=5001, page=1, gameplay=True) -> CleanedVideoBundle:
    meta = RawVideoMeta(
        bvid=bvid,
        aid=90001,
        cid=cid,
        title=f"测试视频 {bvid} P{page}",
        desc="简介",
        up_name="测试UP",
        up_uid=946974,
        duration=240,
        pubdate=1710000000,
        page=page,
        page_count=2,
        tname="手机游戏" if gameplay else "数码",
    )
    return CleanedVideoBundle(
        meta=meta,
        clean_desc="简介",
        timestamps_outline=[],
        subtitles=[CleanedSubtitleParagraph(0.0, 10.0, "开局放技能，然后换人。")],
        pinned_comment=None,
        curated_comments=[],
        high_energy_points=[],
        gameplay=gameplay,
    )


def _new_plugin() -> plugin_main.BilibiliWatchPlugin:
    ctx = FakeContext()
    cfg = {
        "cooldown_seconds": 60,
        "user_daily_quota": 2,
        "quota_exempt_admins": False,
        "ack_enabled": True,
        "ack_template": "正在看视频...",
        "wait_notice_enabled": True,
        "delivery_style": "tool",
        "send_keyframe_image": False,
    }
    return plugin_main.BilibiliWatchPlugin(ctx, config=cfg)


# =====================================================================
# 1. extract_user_question (slash / no-slash / CJK-safe)
# =====================================================================


def test_extract_user_question():
    print(">>> [测试 1] extract_user_question（斜杠/无斜杠/CJK 安全前瞻/过短过滤）...")
    assert extract_user_question("/看视频 BV1xx411c7m9 02:30 放了什么技能？", "BV1xx411c7m9") == "02:30 放了什么技能？"
    assert extract_user_question("看视频 https://www.bilibili.com/video/BV1xx411c7m9?p=2 总结一下配装", "BV1xx411c7m9?p=2") == "总结一下配装"
    assert extract_user_question("/bwatch BV1xx411c7m9 讲了啥", "BV1xx411c7m9") == "讲了啥"
    assert extract_user_question("bwatch av170001 这期核心结论", "av170001") == "这期核心结论"
    # CJK 安全前瞻：不能误伤 "看视频里第2分钟说了啥"
    q_cjk = extract_user_question("看视频里第2分钟说了啥 BV1xx411c7m9", "BV1xx411c7m9")
    assert q_cjk == "看视频里第2分钟说了啥", f"CJK 前瞻被误切: {q_cjk!r}"
    # 过短或仅标点返回空串
    assert extract_user_question("/看视频 BV1xx411c7m9 ？", "BV1xx411c7m9") == ""
    assert extract_user_question("BV1xx411c7m9", "BV1xx411c7m9") == ""
    print("  -> extract_user_question 测试通过！")


# =====================================================================
# 2. Triggers: 冷却/配额不双扣、等待安抚、on_llm_request 注入与追问
# =====================================================================


async def test_triggers_and_llm_hook():
    print(">>> [测试 2] triggers.py 冷却/配额不双扣、等待安抚与 on_llm_request 注入...")
    plugin = _new_plugin()
    try:
        # 2.1 无效文本不扣冷却也不扣配额
        ev_plain = FakeEvent("今天天气真不错", umo="g:1", sender_id="u1")
        await plugin.on_message_detect(ev_plain)
        assert "g:1" not in plugin._guard.pending_triggers
        assert "g:1" not in plugin._guard.cooldown
        assert not plugin._guard.user_quota

        # 2.2 显式指令（带/不带斜杠）被 on_message_detect 放行，不会与 cmd_watch 重复扣配额
        for cmd_text in ("/看视频 BV14KWC6hE9y 讲了啥", "看视频 BV14KWC6hE9y 讲了啥", "bwatch BV14KWC6hE9y"):
            ev_cmd = FakeEvent(cmd_text, umo="g:cmd", sender_id="u_cmd")
            await plugin.on_message_detect(ev_cmd)
        assert "g:cmd" not in plugin._guard.pending_triggers
        assert not plugin._guard.user_quota

        # 2.3 cmd_watch 仅在校验全部通过后才设置 should_call_llm(True)，且仅扣 1 次配额
        ev_bad = FakeEvent("/看视频 没有链接", umo="g:cmd", sender_id="u_cmd")
        out_bad = [x async for x in plugin.cmd_watch(ev_bad)]
        assert out_bad and "用法" in out_bad[0]
        assert ev_bad.call_llm_flag is False

        ev_ok = FakeEvent("/看视频 BV14KWC6hE9y 轴怎么打", umo="g:cmd", sender_id="u_cmd")
        out_ok = [x async for x in plugin.cmd_watch(ev_ok)]
        assert out_ok == []
        assert ev_ok.call_llm_flag is True
        assert plugin._guard.pending_triggers["g:cmd"] == {"ref": "BV14KWC6hE9y", "question": "轴怎么打"}
        today = time.strftime("%Y-%m-%d")
        assert plugin._guard.user_quota[f"{today}|u_cmd"][1] == 1

        # 忙碌时 cmd_watch 不设置 should_call_llm
        ev_busy = FakeEvent("/看视频 BV14KWC6hE9y", umo="g:cmd", sender_id="u_cmd")
        out_busy = [x async for x in plugin.cmd_watch(ev_busy)]
        assert out_busy and "正在看视频" in out_busy[0]
        assert ev_busy.call_llm_flag is False

        # 2.4 等待安抚 + 白名单放行
        plugin._guard.active_jobs["g:wait"] = ActiveJob(started=time.monotonic() - 12, stage="视觉采样")
        ev_stop = FakeEvent("/stop", umo="g:wait")
        await plugin.on_waiting_notice(ev_stop)
        assert not ev_stop.stopped and not ev_stop.sent

        ev_urge = FakeEvent("看完了吗？", umo="g:wait")
        await plugin.on_waiting_notice(ev_urge)
        assert ev_urge.stopped and len(ev_urge.sent) == 1
        assert "视觉采样" in ev_urge.sent[0].chain[0].text
        plugin._guard.active_jobs.pop("g:wait", None)

        # 2.5 handle_llm_request: 处理 pending + 注入 temp context + 摘除 bilibili_watch + 发送关键帧
        scene_img = _make_sample_jpg(plugin.data_dir / "frames" / "BV14KWC6hE9y_5001" / "scene_01.jpg")
        hud_img = _make_sample_jpg(plugin.data_dir / "frames" / "BV14KWC6hE9y_5001" / "dual_hud_01.jpg")
        bundle = _make_bundle()
        plan = GatingPlan(mode=ProcessingMode.VISUAL_MEME, reason="gameplay", category=ContentCategory.GAMEPLAY)

        async def fake_process_video(job, ref, umo="", *, question="", force_no_subtitle=False, budget=None):
            assert budget is not None
            return PipelineResult(
                digest="## 核心结论\n局部数值不确定，请复核。",
                bundle=bundle,
                plan=plan,
                images=[str(hud_img), str(scene_img)],
            )

        plugin._orchestrator.process_video = fake_process_video  # type: ignore[method-assign]
        plugin.cfg.send_keyframe_image = True

        req = SimpleNamespace(
            prompt="原始提示",
            extra_user_content_parts=[],
            func_tool=FakeToolMgr(["bilibili_watch", "bilibili_frame", "bilibili_up"]),
        )
        ev_req = FakeEvent("看视频 BV14KWC6hE9y 轴怎么打", umo="g:cmd")
        await plugin.on_llm_request_hook(ev_req, req)
        assert len(req.extra_user_content_parts) == 1
        part = req.extra_user_content_parts[0]
        assert part.is_temp is True
        assert "测试视频 BV14KWC6hE9y" in part.text and "bilibili_frame" in part.text and "bilibili_up" in part.text
        assert "bilibili_watch" not in req.func_tool.names
        assert "bilibili_frame" in req.func_tool.names
        # ACK + keyframe image（应跳过 dual_hud_ 优先发送 scene_01.jpg）
        assert len(ev_req.sent) == 2
        assert ev_req.sent[1].chain[0].file == str(scene_img)
        assert "g:cmd" not in plugin._guard.active_jobs

        # 2.6 追问注入（无 extra_user_content_parts 时回退到 req.prompt；支持引用 Reply 自动触发）
        req_follow = SimpleNamespace(prompt="请问刚才视频里配装是什么？")
        ev_follow = FakeEvent("请问刚才视频里配装是什么？", umo="g:cmd")
        await plugin.on_llm_request_hook(ev_follow, req_follow)
        assert "BV14KWC6hE9y" in req_follow.prompt and "bilibili_up" in req_follow.prompt

        req_reply = SimpleNamespace(prompt="这个结论靠谱吗")
        ev_reply = FakeEvent("再解释一下", umo="g:cmd")
        ev_reply.message_obj.message = [SimpleNamespace(type="reply", id="msg123")]
        await plugin.on_llm_request_hook(ev_reply, req_reply)
        assert "BV14KWC6hE9y" in req_reply.prompt and "Image unavailable" in req_reply.prompt
    finally:
        await plugin.terminate()
    print("  -> triggers & llm_request hook 测试通过！")


# =====================================================================
# 3. Commands: /看帧、/看主页、/bili登录、/bili注销、/bili状态
# =====================================================================


async def test_commands():
    print(">>> [测试 3] commands.py /看帧、/看主页、/bili状态、管理员命令...")
    plugin = _new_plugin()
    try:
        bundle = _make_bundle()
        plugin._session_store.put("g:2", bundle, "摘要")

        fake_frame = _make_sample_jpg(
            plugin.data_dir / "frames" / "BV14KWC6hE9y_5001" / "requested" / "f_30.jpg",
            size=(1280, 720),
        )
        fake_client = SimpleNamespace(
            get_stream_info=lambda bvid, cid, purpose=StreamPurpose.SHARP_1080P30: StreamInfo(
                video_url="https://cdn/1080p.m4s", width=1920, height=1080, fps=30.0
            ),
            media_headers=lambda: {"Referer": "https://www.bilibili.com/", "User-Agent": "UA", "Cookie": "SESSDATA=s"},
            check_cookie_refresh=lambda: {"ok": True, "refresh": True, "timestamp": 1730000000000},
            ensure_buvid=lambda: None,
            wbi_sign=lambda p: dict(p, w_rid="r", wts="1"),
            get_json=lambda url, **kw: {
                "code": 0,
                "data": {
                    "card": {"name": "影视飓风", "sign": "无限进步", "level_info": {"current_level": 6}, "fans": 10000000},
                    "archive_count": 420,
                    "list": {"vlist": [{"title": "最新评测1"}]},
                },
            },
        )
        plugin._orchestrator.get_bili_client = lambda: fake_client  # type: ignore[method-assign]
        plugin._media_extractor.extract_frames = lambda *a, **kw: [(fake_frame, 30.0)]  # type: ignore[method-assign]

        # /看帧 00:30 bottom
        ev_f = FakeEvent("/看帧 00:30 bottom", umo="g:2")
        res_f = [x async for x in plugin.cmd_frame(ev_f)]
        assert res_f == [] and len(ev_f.sent) == 1
        assert len(ev_f.sent[0].chain) == 4  # Plain + full Image + Plain(bottom) + cropped Image

        # /看主页 UID
        ev_up = FakeEvent("/看主页 946974", umo="g:2")
        res_up = [x async for x in plugin.cmd_up(ev_up)]
        assert "影视飓风" in res_up[0] and "最新评测1" in res_up[0]

        # /bili注销 权限校验
        ev_non_admin = FakeEvent("/bili注销", umo="g:2", admin=False)
        res_na = [x async for x in plugin.cmd_logout(ev_non_admin)]
        assert "只有管理员" in res_na[0]

        ev_admin = FakeEvent("/bili注销", umo="g:2", admin=True)
        res_ad = [x async for x in plugin.cmd_logout(ev_admin)]
        assert "已成功注销" in res_ad[0]

        # /bili状态 含 Cookie 刷新建议与版本
        plugin.cfg.sessdata = "sess_demo"
        ev_st = FakeEvent("/bili状态", umo="g:2")
        res_st = [x async for x in plugin.cmd_status(ev_st)]
        assert "v2.0.1" in res_st[0]
        assert "建议重新扫码刷新" in res_st[0]
        assert "图文混合看图: 已启用" in res_st[0]
    finally:
        await plugin.terminate()
    print("  -> commands.py 测试通过！")


# =====================================================================
# 4. Tools: bilibili_watch, bilibili_transcript, bilibili_frame, NEW bilibili_up
# =====================================================================


async def test_all_four_llm_tools():
    print(">>> [测试 4] tools.py 四大 LLM 工具（watch / transcript / frame / NEW up）...")
    plugin = _new_plugin()
    try:
        bundle_p2 = _make_bundle(bvid="BV14KWC6hE9y", cid=5002, page=2, gameplay=True)
        plan = GatingPlan(mode=ProcessingMode.VISUAL_MEME, reason="gameplay", category=ContentCategory.GAMEPLAY)

        # 4.1 bilibili_watch
        async def fake_proc(job, ref, umo="", *, question="", force_no_subtitle=False, budget=None):
            return PipelineResult(digest="完整打法报告", bundle=bundle_p2, plan=plan, images=[])

        plugin._orchestrator.process_video = fake_proc  # type: ignore[method-assign]
        ev = FakeEvent(umo="g:tools")
        w_out = await plugin.tool_watch(ev, "https://www.bilibili.com/video/BV14KWC6hE9y?p=2", "怎么配队")
        assert "完整打法报告" in w_out and "BV14KWC6hE9y" in w_out

        # 4.2 bilibili_transcript (多 P + find_any)
        plugin._transcripts.save(
            TranscriptRecord(
                bvid="BV14KWC6hE9y",
                cid=5002,
                title="P2 复盘",
                source="official",
                trust="official",
                duration=240.0,
                lines=[
                    TranscriptLine(5.0, 12.0, "这里先开亚子再开日鞠"),
                    TranscriptLine(30.0, 40.0, "二阶段留满费进场"),
                ],
            ),
            cid=5002,
        )
        # 无参按最近会话 P2 cid 检索
        t_out1 = await plugin.tool_transcript(ev, keyword="亚子")
        assert "这里先开亚子再开日鞠" in t_out1 and "官方字幕" in t_out1

        # 新会话仅传 bvid（无 cid）通过 find_any 自动命中 {bvid}_{cid}.json
        ev_other = FakeEvent(umo="g:other")
        t_out2 = await plugin.tool_transcript(ev_other, keyword="二阶段", bvid="BV14KWC6hE9y")
        assert "二阶段留满费进场" in t_out2

        # 4.3 bilibili_frame: 缓存命中、SHARP_1080P30 + region 裁切、区间联表、send_to_chat
        workdir = plugin.data_dir / "frames" / "BV14KWC6hE9y_5002"
        thumbs_dir = workdir / "thumbs"
        thumbs_dir.mkdir(parents=True, exist_ok=True)
        (workdir / "sample_meta.json").write_text('{"thumb_fps": 1.0}', encoding="utf-8")
        for idx in range(1, 12):
            _make_sample_jpg(thumbs_dir / f"{idx:05d}.jpg", size=(640, 360))

        extract_calls: list[str] = []
        stream_purposes: list[StreamPurpose] = []

        fake_client = SimpleNamespace(
            resolve_ref=lambda x: x,
            get_stream_info=lambda bvid, cid, purpose=StreamPurpose.SHARP_1080P30: (
                stream_purposes.append(purpose),
                StreamInfo(video_url="https://cdn/v.m4s", width=1920, height=1080, fps=30.0),
            )[1],
            media_headers=lambda: {"Referer": "https://www.bilibili.com/", "User-Agent": "UA", "Cookie": ""},
            ensure_buvid=lambda: None,
            wbi_sign=lambda p: dict(p, w_rid="r", wts="1"),
            get_json=lambda url, **kw: {},
        )
        plugin._orchestrator.get_bili_client = lambda: fake_client  # type: ignore[method-assign]

        def fake_extract_frames(url, times, out_dir, *a, **kw):
            extract_calls.append("single")
            p = _make_sample_jpg(Path(out_dir) / f"single_{int(times[0])}.jpg", size=(1280, 720))
            return [(p, float(times[0]))]

        def fake_extract_range(url, start_s, end_s, count, out_dir, *a, **kw):
            extract_calls.append("range")
            return [
                (_make_sample_jpg(Path(out_dir) / f"rng_{i}.jpg", size=(640, 360)), float(start_s + i * 2))
                for i in range(3)
            ]

        plugin._media_extractor.extract_frames = fake_extract_frames  # type: ignore[method-assign]
        plugin._media_extractor.extract_frame_range = fake_extract_range  # type: ignore[method-assign]

        # 4.3a 缓存命中（region=none, send_to_chat=False -> 不调用 extract_frames）
        res_cache = await plugin.tool_frame(ev, "00:10", region="none", send_to_chat=False)
        assert extract_calls == []
        assert any(c.type == "image" for c in res_cache.content)

        # 4.3b 单帧 SHARP_1080P30 + region=auto（gameplay 自动底栏裁切）+ send_to_chat=True
        res_zoom = await plugin.tool_frame(ev, "00:45", region="auto", send_to_chat=True)
        assert extract_calls == ["single"]
        assert stream_purposes[-1] == StreamPurpose.SHARP_1080P30
        imgs = [c for c in res_zoom.content if c.type == "image"]
        assert len(imgs) == 2  # 整帧 + bottom 裁片
        assert len(ev.sent) == 1

        # 4.3c 区间连续抽帧联表
        res_rng = await plugin.tool_frame(ev, "00:20", end_time="00:26", send_to_chat=True)
        assert "range" in extract_calls
        assert any(c.type == "image" for c in res_rng.content)
        assert len(ev.sent) == 2

        # 4.4 NEW bilibili_up: UID、单命中昵称、多命中消歧、空结果
        def fake_up_json(url: str, **kw):
            if "/web-interface/card?mid=946974" in url:
                return {
                    "code": 0,
                    "data": {
                        "card": {"name": "影视飓风", "sign": "无限进步", "level_info": {"current_level": 6}, "fans": 10_000_000},
                        "archive_count": 420,
                    },
                }
            if "/x/space/wbi/arc/search" in url:
                return {
                    "code": 0,
                    "data": {
                        "list": {"vlist": [{"title": "画质评测"}, {"title": "相机横评"}]},
                        "page": {"count": 420},
                    },
                }
            if "/wbi/search/type" in url:
                if "%E7%8B%AC%E4%B8%80%E6%97%A0%E4%BA%8C" in url or "独一无二" in url:
                    return {
                        "code": 0,
                        "data": {
                            "result": [
                                {"mid": 946974, "uname": "影视飓风", "usign": "无限进步", "fans": 10_000_000, "videos": 420}
                            ]
                        },
                    }
                if "%E5%BD%B1%E8%A7%86" in url or "影视" in url:
                    return {
                        "code": 0,
                        "data": {
                            "result": [
                                {"mid": 946974, "uname": "影视飓风", "usign": "无限进步", "fans": 10_000_000, "videos": 420, "official_verify": {"desc": "知名UP主"}},
                                {"mid": 123456, "uname": "影视解说小王", "usign": "电影解说", "fans": 50_000, "videos": 80},
                            ]
                        },
                    }
                return {"code": 0, "data": {"result": []}}
            return {}

        fake_client.get_json = fake_up_json
        # 精确 UID / 空间链接
        up_uid = await plugin.tool_up(ev, "https://space.bilibili.com/946974/video")
        assert "影视飓风" in up_uid and "画质评测" in up_uid and "UID: 946974" in up_uid
        # 昵称单命中 -> 自动拉取完整 UpProfile
        up_single = await plugin.tool_up(ev, "独一无二")
        assert "影视飓风" in up_single and "相机横评" in up_single
        # 昵称多命中 -> 返回带 UID 的候选消歧清单
        up_multi = await plugin.tool_up(ev, "影视")
        assert "946974" in up_multi and "123456" in up_multi and "bilibili_up" in up_multi
        # 无匹配
        up_none = await plugin.tool_up(ev, "不存在的UP名称XYZ")
        assert "未找到" in up_none
    finally:
        await plugin.terminate()
    print("  -> 四大 LLM 工具测试通过！")


# =====================================================================
# 5. 架构与卫生审计：main.py < 350 行、v2.0.0、零 logging、全局零 legacy 导入
# =====================================================================


def test_repo_architecture_audit():
    print(">>> [测试 5] 架构审计（main.py < 350 行、v2.0.0、零 logging、全局零 legacy 导入）...")
    main_path = PROJECT_ROOT / "main.py"
    main_lines = main_path.read_text(encoding="utf-8").splitlines()
    assert len(main_lines) < 350, f"main.py 行数应 < 350，实际 {len(main_lines)}"
    assert plugin_main.PLUGIN_VERSION == "2.0.1"

    legacy_prefixes = (
        "core.client",
        "core.cleaner",
        "core.gating",
        "core.media",
        "core.perception",
        "core.asr",
        "core.auth",
    )
    # 确认旧目录已被彻底清理
    for old_dir in ("client", "cleaner", "gating", "media", "perception", "asr", "auth"):
        assert not (PROJECT_ROOT / "core" / old_dir).exists(), f"遗留目录未清理: core/{old_dir}"

    # 扫描 main.py + core/**/*.py + tests/**/*.py
    targets = [main_path]
    targets.extend(sorted((PROJECT_ROOT / "core").rglob("*.py")))
    targets.extend(sorted((PROJECT_ROOT / "tests").rglob("*.py")))

    for py_file in targets:
        if "__pycache__" in py_file.parts:
            continue
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert alias.name != "logging" and not alias.name.startswith("logging."), (
                        f"{py_file} 违规导入 logging"
                    )
                    assert not alias.name.startswith(legacy_prefixes), (
                        f"{py_file} 违规导入旧包 {alias.name}"
                    )
            elif isinstance(node, ast.ImportFrom):
                mod = node.module or ""
                assert mod != "logging" and not mod.startswith("logging."), (
                    f"{py_file} 违规 from logging 导入"
                )
                assert not mod.startswith(legacy_prefixes), (
                    f"{py_file} 违规从旧包导入 {mod}"
                )
    print(f"  -> 架构审计通过（main.py 共 {len(main_lines)} 行，扫描 {len(targets)} 个 Python 文件均零 logging/legacy 导入）！")


def run_all() -> None:
    test_extract_user_question()
    asyncio.run(test_triggers_and_llm_hook())
    asyncio.run(test_commands())
    asyncio.run(test_all_four_llm_tools())
    test_repo_architecture_audit()
    print("[PASS] All v2 core/bot & main.py integration tests passed successfully!")


if __name__ == "__main__":
    run_all()
