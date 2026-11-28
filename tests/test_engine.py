"""v2.0 core/engine 端到端离线单测（使用 Pillow 合成图像 + 内存 mock，零网络、零真实 ffmpeg）。

覆盖：
1. GuardManager（指令识别、日配额、管理员豁免、冷却窗口）与零 logging / 零旧包依赖审计；
2. SessionStore（5 视频窗口、跨视频对比、定向匹配、三工具提示）；
3. TranscriptStore（(bvid, cid) 隔离、origins 合并、{bvid}.json 回退、find_any 多 P 扫描）；
4. SubagentRunner（Provider 优先级、阶梯减图保 comment_board+dual_hud、TimeBudget 动态超时与原文兜底）；
5. VideoOrchestrator 端到端：
   - 游戏实况：SHARP_1080P30 + comment_board 置顶练度图板优先 + dual_hud 事件帧 + scene + 视频级缓存；
   - 知识图文：videoshot 零解码快路径 + 原文落盘 + force_no_subtitle 仿真转 VISUAL_MEME；
   - ASR 原文缓存命中复用 + AUDIO_ONLY 并发分块 ASR（segments 时间戳）；
   - 线程安全 BiliClient 凭据复用/重建 + 取消安全 Single-Flight 并发合并与故障恢复。
"""

from __future__ import annotations

import ast
import asyncio
import io
import sys
import tempfile
import time
import types
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

STUB_ROOT = PROJECT_ROOT / "tests" / "stub"
if str(STUB_ROOT) not in sys.path:
    sys.path.insert(0, str(STUB_ROOT))

from PIL import Image, ImageDraw

from core.bili.auth import CredentialManager
from core.config import AppConfig
from core.engine import (
    FALLBACK_DIGEST_MARKER,
    PLUGIN_COMMAND_NAMES,
    ActiveJob,
    GuardManager,
    PipelineResult,
    SessionStore,
    SubagentRunner,
    TranscriptLine,
    TranscriptRecord,
    TranscriptStore,
    VideoOrchestrator,
)
import core.engine.orchestrator as orch_mod
from core.ingest.asr import ASRResult
from core.models import (
    CleanedOutlineItem,
    CleanedSubtitleParagraph,
    CleanedVideoBundle,
    CommentImage,
    ContentCategory,
    EvidenceBundle,
    GatingPlan,
    ProcessingMode,
    RawComment,
    RawDanmakuItem,
    RawSubtitleItem,
    RawVideoMeta,
    Sample,
    SamplingResult,
    SheetInfo,
    StreamInfo,
    StreamPurpose,
    SubtitleTrack,
    TimeBudget,
    VideoShot,
)
from core.vision.ffmpeg import MediaExtractor


# ---------------------------------------------------------------------
# 合成图像与 Mock 辅助工具
# ---------------------------------------------------------------------


def _make_jpeg_bytes(w: int, h: int, bg: tuple[int, int, int], accent: tuple[int, int, int]) -> bytes:
    img = Image.new("RGB", (w, h), bg)
    draw = ImageDraw.Draw(img)
    draw.rectangle([10, 10, w - 10, h - 10], outline=accent, width=6)
    draw.line([0, 0, w, h], fill=accent, width=5)
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=90)
    return buf.getvalue()


def _make_sprite_bytes(cols: int = 3, rows: int = 2, w: int = 160, h: int = 90) -> bytes:
    img = Image.new("RGB", (cols * w, rows * h), (20, 40, 70))
    draw = ImageDraw.Draw(img)
    for r in range(rows):
        for c in range(cols):
            x0, y0 = c * w, r * h
            fill = (40 + c * 65, 65 + r * 80, 130)
            draw.rectangle([x0 + 4, y0 + 4, x0 + w - 4, y0 + h - 4], fill=fill, outline=(255, 255, 255), width=3)
            draw.line([x0 + 12, y0 + 12, x0 + w - 12, y0 + h - 12], fill=(255, 210, 50), width=4)
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=90)
    return buf.getvalue()


def _create_synthetic_sampling(workdir: Path, *, dual_hud: bool, count: int = 12) -> SamplingResult:
    thumb_dir = workdir / "thumbs"
    hud_dir = workdir / "hud"
    top_dir = workdir / "hud_top"
    thumb_dir.mkdir(parents=True, exist_ok=True)
    hud_dir.mkdir(parents=True, exist_ok=True)
    if dual_hud:
        top_dir.mkdir(parents=True, exist_ok=True)

    thumbs: list[Sample] = []
    huds: list[Sample] = []
    for i in range(count):
        t_path = thumb_dir / f"{i + 1:05d}.jpg"
        t_path.write_bytes(
            _make_jpeg_bytes(320, 180, (30 + i * 15, 50 + (i % 4) * 35, 90), (240, 200, 40))
        )
        thumbs.append(Sample(index=i + 1, time=float(i * 15 + 5), thumb=t_path))

        if dual_hud:
            b_path = hud_dir / f"{i + 1:05d}.jpg"
            b_path.write_bytes(
                _make_jpeg_bytes(960, 220, (25 + (i % 5) * 30, 40, 70 + i * 12), (255, 190, 50))
            )
            ht_path = top_dir / f"{i + 1:05d}.jpg"
            ht_path.write_bytes(
                _make_jpeg_bytes(960, 160, (20, 35 + (i % 3) * 45, 80 + i * 10), (90, 240, 180))
            )
            huds.append(Sample(index=i + 1, time=float(i * 10 + 4), hud=b_path, hud_top=ht_path))

    return SamplingResult(
        thumbs=thumbs,
        huds=huds,
        thumb_fps=0.5,
        hud_interval=10.0 if dual_hud else 0.0,
        duration=200.0,
        source="ffmpeg",
    )


class FakeEvent:
    def __init__(self, sender_id: str = "u1", is_admin: bool = False):
        self._sender_id = sender_id
        self._is_admin = is_admin

    def get_sender_id(self) -> str:
        return self._sender_id

    def is_admin(self) -> bool:
        return self._is_admin


class FakeContext:
    def __init__(self, handler=None, global_id: str = "global-vlm", session_id: str = "session-vlm"):
        self.handler = handler
        self.global_id = global_id
        self.session_id = session_id
        self.calls: list[dict] = []

    async def get_using_provider_async(self, umo=None):
        pid = self.session_id if umo else self.global_id
        if not pid:
            return None
        ctx = self

        class _Prov:
            provider_config = {"id": pid}

            def meta(self):
                return types.SimpleNamespace(id=pid)

            async def text_chat(self, **kwargs):
                ctx.calls.append({"via": "text_chat", "provider_id": pid, **kwargs})
                if ctx.handler:
                    return await ctx.handler("text_chat", pid, kwargs)
                return types.SimpleNamespace(completion_text="## 📌 核心概览\ntext_chat OK")

        return _Prov()

    async def llm_generate(self, chat_provider_id: str = "", **kwargs):
        self.calls.append({"via": "llm_generate", "provider_id": chat_provider_id, **kwargs})
        if self.handler:
            return await self.handler("llm_generate", chat_provider_id, kwargs)
        return types.SimpleNamespace(completion_text="## 📌 核心概览\nllm_generate OK")


class FakeBiliClient:
    def __init__(
        self,
        meta: RawVideoMeta,
        *,
        comments: list[RawComment] | None = None,
        danmaku: list[RawDanmakuItem] | None = None,
        track: SubtitleTrack | None = None,
        view_points: list[dict] | None = None,
        pbp: dict | None = None,
        videoshot: VideoShot | None = None,
        raw_map: dict[str, bytes] | None = None,
        stream_info: StreamInfo | None = None,
        delay: float = 0.0,
    ):
        self.meta = meta
        self.comments = comments or []
        self.danmaku = danmaku or []
        self.track = track or SubtitleTrack()
        self.view_points = view_points or []
        self.pbp = pbp or {}
        self.videoshot = videoshot
        self.raw_map = raw_map or {}
        self.stream_info = stream_info or StreamInfo(
            video_url="https://cdn.example.com/v.m4s",
            audio_url="https://cdn.example.com/a.m4s",
            width=1920,
            height=1080,
            fps=30.0,
            quality=80,
            codecid=7,
        )
        self.delay = delay
        self.meta_calls = 0
        self.player_extras_calls = 0
        self.stream_purposes: list[StreamPurpose] = []
        self.requested_urls: list[str] = []

    def media_headers(self) -> dict[str, str]:
        return {"Referer": "https://www.bilibili.com/", "User-Agent": "UA", "Cookie": "SESSDATA=abc"}

    def get_video_meta(self, ref: str, page: int | None = None) -> RawVideoMeta:
        self.meta_calls += 1
        return self.meta

    def get_danmaku(self, cid: int) -> list[RawDanmakuItem]:
        if self.delay:
            time.sleep(self.delay)
        return list(self.danmaku)

    def get_comments(self, aid: int, limit: int = 40) -> list[RawComment]:
        return list(self.comments)

    def get_player_extras(self, bvid: str, cid: int) -> tuple[SubtitleTrack, list[dict]]:
        self.player_extras_calls += 1
        return self.track, list(self.view_points)

    def get_pbp(self, cid: int) -> dict:
        return dict(self.pbp)

    def get_videoshot(self, bvid: str, cid: int) -> VideoShot | None:
        return self.videoshot

    def get_stream_info(self, bvid: str, cid: int, purpose: StreamPurpose = StreamPurpose.SHARP_1080P30) -> StreamInfo:
        self.stream_purposes.append(purpose)
        return self.stream_info

    def request_raw(self, url: str) -> bytes:
        self.requested_urls.append(url)
        if url in self.raw_map:
            return self.raw_map[url]
        return _make_jpeg_bytes(480, 270, (40, 80, 120), (255, 220, 60))


# ---------------------------------------------------------------------
# 单元测试
# ---------------------------------------------------------------------


def test_guard_manager_and_hygiene():
    print(">>> [测试 1] GuardManager 权限/配额/冷却/指令识别 + 零 logging 与零旧包依赖...")
    cfg = AppConfig(user_daily_quota=2, quota_exempt_admins=True, cooldown_seconds=10)
    gm = GuardManager(cfg)

    assert "看视频" in PLUGIN_COMMAND_NAMES and "bup" in PLUGIN_COMMAND_NAMES
    assert gm.is_plugin_command("/看视频 BV14KWC6hE9y")
    assert gm.is_plugin_command("看视频 BV14KWC6hE9y")
    assert gm.is_plugin_command("/bili_status")
    assert not gm.is_plugin_command("帮我看看这个视频 BV14KWC6hE9y")

    user_ev = FakeEvent("u1", is_admin=False)
    admin_ev = FakeEvent("adm", is_admin=True)
    assert gm.is_admin(admin_ev) and not gm.is_admin(user_ev)
    assert gm.quota_ok(user_ev) is True
    assert gm.quota_ok(user_ev) is True
    assert gm.quota_ok(user_ev) is False  # 超过 2 次
    assert gm.quota_ok(admin_ev) is True  # 管理员豁免
    assert gm.quota_ok(admin_ev) is True
    assert gm.quota_ok(admin_ev) is True

    assert gm.cooldown_ok("group:1") is True
    assert gm.cooldown_ok("group:1") is False
    assert gm.cooldown_ok("group:2") is True

    # AST 审计：零 import logging、零旧 legacy 包依赖
    engine_dir = PROJECT_ROOT / "core" / "engine"
    for py_file in sorted(engine_dir.glob("*.py")):
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert alias.name != "logging", f"{py_file.name} 禁止 import logging"
                    assert not alias.name.startswith(
                        ("core.client", "core.cleaner", "core.gating", "core.media", "core.perception", "core.asr", "core.auth")
                    ), f"{py_file.name} 禁止依赖旧包 {alias.name}"
            elif isinstance(node, ast.ImportFrom):
                mod = node.module or ""
                assert mod != "logging", f"{py_file.name} 禁止 from logging import ..."
                assert not mod.startswith(
                    ("core.client", "core.cleaner", "core.gating", "core.media", "core.perception", "core.asr", "core.auth")
                ), f"{py_file.name} 禁止依赖旧包 {mod}"
    print("  -> GuardManager 全部行为与 AST 边界审计通过")


def test_session_store_5_video_compare_and_tools():
    print(">>> [测试 2] SessionStore 5 视频窗口、跨视频对比与三工具提示...")
    store = SessionStore(ttl_seconds=1800, max_entries=10, max_per_session=5)
    umo = "group:888"

    for i in range(1, 7):
        meta = RawVideoMeta(
            bvid=f"BV1Engine000{i}", aid=i, cid=100 + i, title=f"视频{i}", desc="",
            up_name=f"作者{i}", up_uid=i, duration=120, pubdate=0,
        )
        bundle = CleanedVideoBundle(
            meta=meta, clean_desc="", timestamps_outline=[], subtitles=[],
            pinned_comment=RawComment(uname=f"作者{i}", content=f"置顶内容{i}", like=5, pinned=True),
            curated_comments=[], high_energy_points=[],
        )
        store.put(umo, bundle, f"摘要文本{i}")

    vids = store.list_session_videos(umo)
    assert len(vids) == 5
    assert [v.bundle.meta.bvid for v in vids] == [f"BV1Engine000{i}" for i in (6, 5, 4, 3, 2)]
    assert store.get(umo, "BV1Engine0001") is None
    assert store.get(umo, "BV1Engine0004") is not None

    assert not store.is_followup_message(umo, "今天气温多少度？")
    assert store.is_followup_message(umo, "这两个视频对比哪个好？")
    assert store.is_followup_message(umo, "你对这些模型的表现怎看，结合价格来讲呢？")
    assert store.is_followup_message(umo, "你仔细截图认一下")
    assert store.is_followup_message(umo, "那我再问一句", has_reply=True)
    assert not store.is_followup_message(umo, "那我再问一句", has_reply=False)
    assert store.is_comparison_message("上一个和这个有什么区别")
    assert not store.is_comparison_message("刚才那个视频讲了什么")

    cmp_prompt = store.build_followup_prompt(umo, "两个视频对比一下")
    assert cmp_prompt and "摘要文本5" in cmp_prompt and "摘要文本6" in cmp_prompt
    assert "Image unavailable" in cmp_prompt and "严禁凭空编造" in cmp_prompt
    for tool in ("bilibili_frame", "bilibili_transcript", "bilibili_up"):
        assert tool in cmp_prompt, f"对比追问缺少 {tool}"

    targeted = store.build_followup_prompt(umo, "作者3那个视频讲了什么")
    assert targeted and "摘要文本3" in targeted and "bilibili_up" in targeted
    assert len(store.list_recent(limit=10)) == 5
    print("  -> SessionStore 5 视频窗口、对比追问与三工具提示全部通过")


def test_transcript_store_cid_isolation_and_find_any():
    print(">>> [测试 3] TranscriptStore (bvid, cid) 隔离、origins 合并与 find_any 多 P 扫描...")
    with tempfile.TemporaryDirectory() as tmp:
        store = TranscriptStore(Path(tmp), ttl_hours=72, max_entries=10)
        r1 = TranscriptRecord(
            bvid="BV1MultiPart1", cid=101, title="P1", source="ai", trust="ok", duration=100.0,
            lines=[TranscriptLine(0.0, 5.0, "第一分P的关键词苹果")],
            origins=["group:1"],
        )
        r2 = TranscriptRecord(
            bvid="BV1MultiPart1", cid=202, title="P2", source="asr", trust="ok", duration=120.0,
            lines=[TranscriptLine(10.0, 15.0, "第二分P的关键词香蕉")],
            origins=["group:2"],
        )
        store.save(r1, cid=101)
        time.sleep(0.02)
        store.save(r2, cid=202)
        # 再次保存同一 (bvid, cid) 应合并 origins
        store.save(
            TranscriptRecord(
                bvid="BV1MultiPart1", cid=202, title="P2", source="asr", trust="ok", duration=120.0,
                lines=r2.lines, origins=["group:3"],
            ),
            cid=202,
        )

        got1 = store.get("BV1MultiPart1", cid=101)
        got2 = store.get("BV1MultiPart1", cid=202)
        assert got1 and got1.cid == 101 and "苹果" in got1.lines[0].text
        assert got2 and got2.cid == 202 and got2.origins == ["group:2", "group:3"]
        assert store.get("BV1MultiPart1", cid=0) is None

        # find_any 在无 {bvid}.json 时扫描最新 {bvid}_*.json
        any_rec = store.find_any("BV1MultiPart1")
        assert any_rec is not None and any_rec.cid == 202
        hits = store.search("BV1MultiPart1", keyword="香蕉", cid=0)
        assert len(hits) == 1 and hits[0].start == 10.0

        # 写入无 cid 兼容文件后，未命中的新 cid 回退读取 {bvid}.json
        legacy = TranscriptRecord(
            bvid="BV1Legacy0001", title="旧版", source="official", trust="official",
            lines=[TranscriptLine(1.0, 3.0, "兼容测试")],
        )
        store.save(legacy, cid=0)
        fb = store.get("BV1Legacy0001", cid=999)
        assert fb is not None and fb.lines[0].text == "兼容测试"
    print("  -> TranscriptStore (bvid, cid) 隔离、origins 合并与 find_any 通过")


async def test_subagent_runner_timebudget_degradation_and_fallback():
    print(">>> [测试 4] SubagentRunner 动态 TimeBudget、阶梯减图与原文兜底...")
    meta = RawVideoMeta(
        bvid="BV14KWC6hE9y", aid=1, cid=2, title="平民一刀格里高利tm3984",
        desc="简介说明", up_name="UP", up_uid=9, duration=240, pubdate=0,
        tid=172, tname="手机游戏", tags=["蔚蓝档案", "总力战"],
    )
    bundle = CleanedVideoBundle(
        meta=meta, clean_desc="简介说明",
        timestamps_outline=[CleanedOutlineItem(seconds=30.0, title="一阶段", source="desc")],
        subtitles=[
            CleanedSubtitleParagraph(0.0, 10.0, "开局水花启动"),
            CleanedSubtitleParagraph(10.0, 20.0, "有请我们的甲方加速器", is_sponsor=True),
        ],
        pinned_comment=RawComment(uname="UP", content="参考轴见 BV1gmD8B8EFS", like=50, pinned=True),
        curated_comments=["@路人（赞 10）：很好抄"],
        high_energy_points=[],
        linked_bvids=["BV1gmD8B8EFS"],
    )
    plan = GatingPlan(
        mode=ProcessingMode.VISUAL_MEME, reason="gp", category=ContentCategory.GAMEPLAY,
        stream_purpose=StreamPurpose.SHARP_1080P30, need_frames=True, system_prompt_type="gameplay",
        gameplay=True, need_hud=True, need_dual_hud=True, include_comment_images=True,
    )
    evidence = EvidenceBundle(
        sheets=[
            SheetInfo(index=1, kind="comment_board", cells=5, sheet_no=1),
            SheetInfo(index=2, kind="dual_hud", start=0, end=60, cells=18, interval=2.0, sheet_no=1),
            SheetInfo(index=3, kind="dual_hud", start=62, end=120, cells=18, interval=2.0, sheet_no=2),
            SheetInfo(index=4, kind="dual_hud", start=122, end=180, cells=18, interval=2.0, sheet_no=3),
            SheetInfo(index=5, kind="scene", start=0, end=100, cells=6, sheet_no=1),
            SheetInfo(index=6, kind="scene", start=100, end=200, cells=6, sheet_no=2),
        ],
        frame_times=[10.0, 60.0, 120.0, 180.0],
        hud_interval=2.0,
        comment_image_count=5,
    )
    imgs = [f"/tmp/img_{i}.jpg" for i in range(1, 7)]

    # 4a: 6 张图失败 -> 自动降级到 4 张（保 comment_board + 首尾 dual_hud + 1 scene）并成功
    async def _degrade_handler(via, pid, kwargs):
        urls = kwargs.get("image_urls") or []
        if len(urls) > 4:
            raise RuntimeError("too many images")
        return types.SimpleNamespace(completion_text=f"成功({len(urls)}张图)")

    ctx1 = FakeContext(handler=_degrade_handler)
    runner1 = SubagentRunner(ctx1, AppConfig(vision_provider_id="custom-vlm"))
    res1 = await runner1.analyze(bundle, plan, evidence, imgs, question="二阶段怎么打", budget=TimeBudget(total_seconds=120))
    assert res1 == "成功(4张图)", res1
    # 确认发给第 2 次重试的是 [img_1, img_2, img_4, img_5]（1 评论图板 + 2 双区 HUD + 1 场景）
    degraded_call = [c for c in ctx1.calls if len(c.get("image_urls") or []) == 4][0]
    assert degraded_call["image_urls"] == [imgs[0], imgs[1], imgs[3], imgs[4]], degraded_call["image_urls"]
    assert "图 1：UP主置顶/精选评论附图拼板" in degraded_call["prompt"]

    # 4b: 动态 TimeBudget 超时 -> 快速取消并产出结构化原文兜底摘要
    async def _slow_handler(via, pid, kwargs):
        await asyncio.sleep(5.0)
        return types.SimpleNamespace(completion_text="太慢了")

    ctx2 = FakeContext(handler=_slow_handler)
    runner2 = SubagentRunner(ctx2, AppConfig())
    t0 = time.monotonic()
    res2 = await runner2.analyze(
        bundle, plan, evidence, imgs[:2], question="配置是什么？",
        budget=TimeBudget(total_seconds=0.35, reserve_seconds=0.05),
    )
    elapsed = time.monotonic() - t0
    assert elapsed < 2.0, f"TimeBudget 未能快速截断超时调用: {elapsed:.2f}s"
    assert res2.startswith(FALLBACK_DIGEST_MARKER), res2
    assert "平民一刀格里高利tm3984" in res2
    assert "BV1gmD8B8EFS" in res2
    assert "开局水花启动" in res2
    assert "甲方加速器" not in res2  # 商单广告不应进入兜底摘录

    # 4c: 默认模型明确不含 image 模态时，有图任务自动择优切换支持 image 的视觉 Provider（并跳过 hy4+responses）
    class _ModalContext(FakeContext):
        def __init__(self):
            super().__init__(global_id="deepseek-responses/MiniMax-M3")

        async def get_using_provider_async(self, umo=None):
            return types.SimpleNamespace(
                provider_config={
                    "id": "deepseek-responses/MiniMax-M3",
                    "type": "openai_responses",
                    "modalities": ["text", "tool_use"],
                }
            )

        def get_all_providers(self):
            return [
                types.SimpleNamespace(
                    provider_config={
                        "id": "deepseek-responses/tencent/hy4-flash",
                        "type": "openai_responses",
                        "enable": True,
                        "modalities": ["text", "image", "tool_use"],
                    }
                ),
                types.SimpleNamespace(
                    provider_config={
                        "id": "deepseek-responses/google/gemini-3.8-flash",
                        "type": "openai_responses",
                        "enable": True,
                        "modalities": ["text", "image", "tool_use"],
                    }
                ),
            ]

    ctx3 = _ModalContext()
    runner3 = SubagentRunner(ctx3, AppConfig())
    res3 = await runner3.analyze(bundle, plan, evidence, imgs[:2], budget=TimeBudget(total_seconds=60))
    assert "llm_generate OK" in res3
    assert ctx3.calls[0]["provider_id"] == "deepseek-responses/google/gemini-3.8-flash", ctx3.calls[0]
    print(f"  -> 阶梯减图保 comment_board+dual_hud、视觉模态自动择优与 TimeBudget({elapsed:.2f}s)截断全部通过")


async def test_orchestrator_gameplay_dual_hud_and_comment_board():
    print(">>> [测试 5] VideoOrchestrator 实机游戏全流程（comment_board + dual_hud + 1080P30 + 缓存）...")
    with tempfile.TemporaryDirectory() as tmp:
        data_dir = Path(tmp)
        cfg = AppConfig(video_cache_ttl_minutes=30, hud_sheet_max=4)
        cred = CredentialManager(data_dir)
        media = MediaExtractor()
        transcripts = TranscriptStore(data_dir / "transcripts")
        sessions = SessionStore()
        captured_prompts: list[str] = []

        async def _llm_ok(via, pid, kwargs):
            captured_prompts.append(kwargs.get("prompt", ""))
            return types.SimpleNamespace(completion_text="## 🎮 对局概览\n格里高利 TM 一刀完成。")

        ctx = FakeContext(handler=_llm_ok)
        subagent = SubagentRunner(ctx, cfg)
        executor = ThreadPoolExecutor(max_workers=2)

        meta = RawVideoMeta(
            bvid="BV14KWC6hE9y", aid=1001, cid=2001, title="平民一刀格里高利tm3984",
            desc="配置见置顶", up_name="蔚蓝作业君", up_uid=100, duration=200, pubdate=0,
            tid=172, tid_v2=2064, tname="手机游戏", tags=["蔚蓝档案", "总力战"],
        )
        pics = [
            CommentImage(url=f"https://i0.hdslb.com/bfs/build_{i}.jpg", width=2372, height=1080, author="蔚蓝作业君", pinned=True, like=99)
            for i in range(1, 6)
        ]
        comments = [
            RawComment(
                uname="蔚蓝作业君",
                content="轴参考 BV1gmD8B8EFS，起手选牌水花，4c auto 后循环",
                like=99,
                pinned=True,
                pictures=pics,
            )
        ]
        fake_client = FakeBiliClient(meta, comments=comments)

        orch = VideoOrchestrator(ctx, cfg, data_dir, cred, media, transcripts, sessions, subagent, executor)
        orch._bili_client = fake_client
        orch._bili_client_sig = ("", "", "")

        sample_calls: list[dict] = []
        orig_sample_stream = orch_mod.sample_stream

        def _mock_sample_stream(*args, **kwargs):
            sample_calls.append({"args": args, "kwargs": kwargs})
            workdir = Path(args[2])
            return _create_synthetic_sampling(workdir, dual_hud=bool(kwargs.get("dual_hud")), count=12)

        orch_mod.sample_stream = _mock_sample_stream
        try:
            job1 = ActiveJob(started=time.monotonic(), stage="init")
            res1 = await orch.process_video(job1, "BV14KWC6hE9y", umo="group:ba")
            assert isinstance(res1, PipelineResult) and not res1.from_cache
            assert res1.plan.category == ContentCategory.GAMEPLAY
            assert res1.plan.stream_purpose == StreamPurpose.SHARP_1080P30
            assert res1.plan.need_dual_hud is True
            assert fake_client.stream_purposes == [StreamPurpose.SHARP_1080P30]
            assert sample_calls and sample_calls[0]["kwargs"].get("dual_hud") is True

            # 顺序验证：comment_board 在最前 -> dual_hud -> scene
            assert res1.evidence is not None
            kinds = [s.kind for s in res1.evidence.sheets]
            assert kinds[0] == "comment_board", kinds
            assert "dual_hud" in kinds and "scene" in kinds, kinds
            assert kinds.index("comment_board") < kinds.index("dual_hud") < kinds.index("scene")
            assert res1.evidence.comment_image_count == 5
            assert all(Path(p).exists() for p in res1.images)

            # 提示词包含拼板、双区 HUD、5 张置顶图和关联参考视频
            prompt = captured_prompts[0]
            for needle in ("UP主置顶/精选评论附图拼板", "上下双区操作栏时间带", "附带 5 张置顶图片", "BV1gmD8B8EFS"):
                assert needle in prompt, f"提示词缺少 {needle}"

            # 会话记忆已沉淀
            assert sessions.get("group:ba", "BV14KWC6hE9y") is not None

            # 第二次调用命中视频级缓存，不再重复拉流与调 VLM
            job2 = ActiveJob(started=time.monotonic(), stage="init")
            res2 = await orch.process_video(job2, "BV14KWC6hE9y", umo="group:ba")
            assert res2.from_cache is True
            assert len(sample_calls) == 1
            assert len(captured_prompts) == 1
        finally:
            orch_mod.sample_stream = orig_sample_stream
            executor.shutdown(wait=True)
    print("  -> 游戏实况 1080P30 + comment_board + dual_hud + 缓存命中全流程通过")


async def test_orchestrator_knowledge_videoshot_and_force_no_subtitle():
    print(">>> [测试 6] VideoOrchestrator 知识 videoshot 零解码 + force_no_subtitle 转 VISUAL_MEME...")
    with tempfile.TemporaryDirectory() as tmp:
        data_dir = Path(tmp)
        cfg = AppConfig(video_cache_ttl_minutes=30)
        cred = CredentialManager(data_dir)
        media = MediaExtractor()
        transcripts = TranscriptStore(data_dir / "transcripts")
        sessions = SessionStore()
        ctx = FakeContext()
        subagent = SubagentRunner(ctx, cfg)
        executor = ThreadPoolExecutor(max_workers=2)

        meta = RawVideoMeta(
            bvid="BV1wZ1sz6ECD", aid=2001, cid=3001,
            title="一口气看懂快充协议与USB-C硬件规范演进原理",
            desc="拆解 PD3.1 与 PPS 协议参数对比",
            up_name="硬核科普", up_uid=200, duration=300, pubdate=0,
            tid=201, tname="科学科普", tags=["科普", "充电", "协议"],
        )
        track = SubtitleTrack(
            items=[
                RawSubtitleItem(i * 10.0, i * 10.0 + 9.0, f"第{i}句讲解快充协议与USB-C硬件参数对比内容详述")
                for i in range(28)
            ],
            source="ai",
            lang="ai-zh",
        )
        sprite_url = "https://i0.hdslb.com/bfs/videoshot/sprite1.jpg"
        videoshot = VideoShot(
            images=[sprite_url],
            index=[0, 0, 20, 80, 140, 200, 260],
            img_x_len=3,
            img_y_len=2,
            img_x_size=160,
            img_y_size=90,
        )
        fake_client = FakeBiliClient(
            meta,
            track=track,
            view_points=[{"from": 10, "content": "协议标准"}, {"from": 150, "content": "参数对比"}],
            videoshot=videoshot,
            raw_map={sprite_url: _make_sprite_bytes(3, 2, 160, 90)},
        )

        orch = VideoOrchestrator(ctx, cfg, data_dir, cred, media, transcripts, sessions, subagent, executor)
        orch._bili_client = fake_client
        orch._bili_client_sig = ("", "", "")

        orig_sample_stream = orch_mod.sample_stream
        ffmpeg_calls: list[dict] = []

        def _mock_sample_stream(*args, **kwargs):
            ffmpeg_calls.append({"args": args, "kwargs": kwargs})
            return _create_synthetic_sampling(Path(args[2]), dual_hud=False, count=10)

        orch_mod.sample_stream = _mock_sample_stream
        try:
            # 6a: 正常路径 -> KNOWLEDGE + videoshot 零 ffmpeg，且原文缓存落盘
            res_k = await orch.process_video(ActiveJob(time.monotonic(), "init"), "BV1wZ1sz6ECD", umo="group:sci")
            assert res_k.plan.category == ContentCategory.KNOWLEDGE
            assert res_k.plan.prefer_videoshot is True
            assert len(fake_client.stream_purposes) == 0, "videoshot 命中时不应拉视频流"
            assert len(ffmpeg_calls) == 0, "videoshot 命中时不应调用 ffmpeg"
            assert res_k.images and all(Path(p).exists() for p in res_k.images)
            saved = transcripts.get("BV1wZ1sz6ECD", cid=3001)
            assert saved is not None and "group:sci" in saved.origins

            # 6b: force_no_subtitle=True -> 跳过字幕/缓存/ASR，转 VISUAL_MEME + FAST_720P
            prev_extras = fake_client.player_extras_calls
            res_nosub = await orch.process_video(
                ActiveJob(time.monotonic(), "init"),
                "BV1wZ1sz6ECD",
                umo="group:sci",
                force_no_subtitle=True,
            )
            assert fake_client.player_extras_calls == prev_extras, "force_no_subtitle 应跳过 get_player_extras"
            assert res_nosub.plan.category == ContentCategory.VISUAL_MEME
            assert res_nosub.plan.stream_purpose == StreamPurpose.FAST_720P
            assert res_nosub.plan.prefer_videoshot is False
            assert fake_client.stream_purposes == [StreamPurpose.FAST_720P]
            assert len(ffmpeg_calls) == 1 and ffmpeg_calls[0]["kwargs"].get("dual_hud") is False

            # 6c: 长知识片（duration=801 > 600s）自动扩展至 12 帧并并发 Range-Seek 720P 清晰帧 + sharp_meta 缓存命中
            from core.vision.cache import find_cached_frame

            long_meta = RawVideoMeta(
                bvid="BV1LongKnow01", aid=2099, cid=3099,
                title="拆解 RTX PRO 6000 Blackwell 完整硬件参数与供电架构",
                desc="13 分钟硬件拆解评测",
                up_name="硬件拆解", up_uid=209, duration=801, pubdate=0,
                tid=95, tname="数码", tags=["拆解", "显卡", "评测"],
            )
            long_track = SubtitleTrack(
                items=[
                    RawSubtitleItem(i * 10.0, i * 10.0 + 9.0, f"第{i}句讲解显卡拆解配置与供电架构详细实测参数")
                    for i in range(75)
                ],
                source="ai",
                lang="ai-zh",
            )
            long_vs = VideoShot(
                images=[sprite_url],
                index=[0, 10, 80, 150, 220, 300, 380, 450, 520, 600, 680, 760],
                img_x_len=3,
                img_y_len=4,
                img_x_size=160,
                img_y_size=90,
            )
            long_client = FakeBiliClient(
                long_meta,
                track=long_track,
                videoshot=long_vs,
                raw_map={sprite_url: _make_sprite_bytes(3, 4, 160, 90)},
            )
            orch._bili_client = long_client
            seek_calls: list[float] = []

            def _fake_extract_frames(url, timestamps, out_dir, height=480, *a, **kw):
                out_dir = Path(out_dir)
                out_dir.mkdir(parents=True, exist_ok=True)
                out = []
                for ts in timestamps:
                    seek_calls.append(float(ts))
                    p = out_dir / f"frame_01_{int(ts)}s.jpg"
                    p.write_bytes(_make_jpeg_bytes(1280, 720, (30, 60, 90), (255, 220, 80)))
                    out.append((p, float(ts)))
                return out

            media.extract_frames = _fake_extract_frames
            res_long = await orch.process_video(ActiveJob(time.monotonic(), "init"), "BV1LongKnow01", umo="group:sci")
            assert res_long.plan.category == ContentCategory.KNOWLEDGE
            assert res_long.plan.target_frame_count == 12
            assert long_client.stream_purposes == [StreamPurpose.FAST_720P]
            assert len(seek_calls) >= 10, f"长知识片应并发抽取 ~12 帧 720P，实际 {len(seek_calls)}"
            assert len(res_long.images) == 2 and all("sharp_sheet_" in p for p in res_long.images), res_long.images
            assert res_long.evidence is not None and "720P" in res_long.evidence.sample_note
            # 验证 sharp_meta.json 能被 find_cached_frame 优先命中
            hit = find_cached_frame(data_dir / "frames" / "BV1LongKnow01_3099", 10.0, tolerance=2.0)
            assert hit is not None and "sharp" in str(hit[0]), hit
        finally:
            orch_mod.sample_stream = orig_sample_stream
            executor.shutdown(wait=True)
    print("  -> KNOWLEDGE videoshot 零解码、长片 720P 清晰帧增强与 force_no_subtitle 转 VISUAL_MEME 全部通过")


async def test_orchestrator_asr_cache_hit_and_chunked_asr():
    print(">>> [测试 7] VideoOrchestrator ASR 原文缓存命中 + AUDIO_ONLY 并发分块 ASR...")
    with tempfile.TemporaryDirectory() as tmp:
        data_dir = Path(tmp)
        cfg = AppConfig(
            asr_provider="siliconflow",
            siliconflow_api_key="fake-key",
            asr_chunk_seconds=120,
            asr_max_seconds=300,
            video_cache_ttl_minutes=0,
        )
        cred = CredentialManager(data_dir)
        media = MediaExtractor()
        transcripts = TranscriptStore(data_dir / "transcripts")
        sessions = SessionStore()
        ctx = FakeContext()
        subagent = SubagentRunner(ctx, cfg)
        executor = ThreadPoolExecutor(max_workers=2)

        meta = RawVideoMeta(
            bvid="BV1NoSubASR01", aid=3001, cid=4001,
            title="深夜随谈：聊聊过去一年工作与生活的心态变化",
            desc="纯口播音频节目", up_name="电台", up_uid=300, duration=200, pubdate=0,
            tid=21, tname="日常", tags=["播客", "日常"],
        )

        # 7a: 预热本地原文缓存 -> 应直接复用并跳过 ASR
        transcripts.save(
            TranscriptRecord(
                bvid=meta.bvid, cid=meta.cid, title=meta.title, source="asr", trust="ok", duration=200.0,
                lines=[
                    TranscriptLine(i * 8.0, i * 8.0 + 7.0, f"缓存的第{i}句口播聊天心得体会内容充实")
                    for i in range(24)
                ],
            ),
            cid=meta.cid,
        )
        fake_client = FakeBiliClient(meta, track=SubtitleTrack())
        orch = VideoOrchestrator(ctx, cfg, data_dir, cred, media, transcripts, sessions, subagent, executor)
        orch._bili_client = fake_client
        orch._bili_client_sig = ("", "", "")

        try:
            res_cached = await orch.process_video(ActiveJob(time.monotonic(), "init"), meta.bvid)
            assert len(fake_client.stream_purposes) == 0, "命中本地原文缓存时不应请求 AUDIO_ONLY 或跑 ASR"
            assert res_cached.plan.category == ContentCategory.SPEECH
            assert not res_cached.plan.need_frames

            # 7b: 换新 cid（无缓存）-> 请求 StreamPurpose.AUDIO_ONLY 并运行并发分块 ASR（带 segments）
            meta2 = RawVideoMeta(
                bvid="BV1NoSubASR02", aid=3002, cid=4002,
                title="深夜随谈第二期：聊聊生活感悟",
                desc="纯口播节目", up_name="电台", up_uid=300, duration=200, pubdate=0,
                tid=21, tname="日常", tags=["播客"],
            )
            fake_client2 = FakeBiliClient(meta2, track=SubtitleTrack())
            orch._bili_client = fake_client2

            asr_calls: list[int] = []

            class _FakeASREngine:
                def transcribe(self, audio_bytes: bytes, fmt: str = "mp3", lang: str = "auto", timeout: int = 120):
                    asr_calls.append(len(audio_bytes))
                    return ASRResult(
                        text="这是一段语音识别出来的口播文字内容",
                        duration_seconds=100.0,
                        segments=[
                            (
                                0.0,
                                45.0,
                                (
                                    "前半段真实时间戳口播内容，今天继续跟大家聊聊过去一年里在工作节奏与日常心态上的变化，"
                                    "从最开始总是焦虑赶进度，到后来慢慢学会给自己留出缓冲和复盘的时间，整个人轻松了许多。"
                                ),
                            ),
                            (
                                45.0,
                                95.0,
                                (
                                    "后半段真实时间戳口播内容，再顺便分享几个平时整理思绪、保持睡眠规律的小习惯，"
                                    "比如每天晚上睡前远离手机、写三行简短日记，坚持下来对情绪稳定和专注力都很有帮助。"
                                ),
                            ),
                        ],
                    )

            orch._get_asr_engine = lambda: _FakeASREngine()
            media.extract_asr_audio = lambda url, out, *a, **kw: (Path(out).write_bytes(b"FAKE_MP3") or True)
            media.slice_audio = lambda src, out, *a, **kw: (Path(out).write_bytes(b"CHUNK_MP3") or True)

            res_asr = await orch.process_video(ActiveJob(time.monotonic(), "init"), meta2.bvid)
            assert fake_client2.stream_purposes == [StreamPurpose.AUDIO_ONLY]
            assert len(asr_calls) == 2, f"200s / 120s 应拆成 2 块并发 ASR，实际 {len(asr_calls)}"
            assert res_asr.bundle.subtitle_track is not None and res_asr.bundle.subtitle_track.source == "asr"
            assert transcripts.get(meta2.bvid, cid=meta2.cid) is not None
        finally:
            executor.shutdown(wait=True)
    print("  -> ASR 原文缓存命中复用与 AUDIO_ONLY 并发分块 ASR（segments）均通过")


async def test_orchestrator_single_flight_cancellation_and_client_reuse():
    print(">>> [测试 8] 线程安全 BiliClient 复用/重建 + 取消安全 Single-Flight...")
    with tempfile.TemporaryDirectory() as tmp:
        data_dir = Path(tmp)
        cfg = AppConfig(video_cache_ttl_minutes=0)
        cred = CredentialManager(data_dir)
        media = MediaExtractor()
        transcripts = TranscriptStore(data_dir / "transcripts")
        sessions = SessionStore()
        ctx = FakeContext()
        subagent = SubagentRunner(ctx, cfg)
        executor = ThreadPoolExecutor(max_workers=2)

        orch = VideoOrchestrator(ctx, cfg, data_dir, cred, media, transcripts, sessions, subagent, executor)

        # 8a: 凭据未变复用同一实例，变更后自动重建并带 extra_cookies
        c1 = orch.get_bili_client()
        c2 = orch.get_bili_client()
        assert c1 is c2
        cred.save({"sessdata": "S1", "bili_jct": "J1", "dedeuserid": "U1"})
        c3 = orch.get_bili_client()
        assert c3 is not c1
        cookie_hdr = c3.media_headers().get("Cookie", "")
        assert "SESSDATA=S1" in cookie_hdr and "bili_jct=J1" in cookie_hdr and "DedeUserID=U1" in cookie_hdr

        # 8b: Single-Flight 并发合并（2 个并发任务只执行 1 次流水线）
        meta = RawVideoMeta(
            bvid="BV1Flight0001", aid=4001, cid=5001,
            title="深夜随谈：并发合并测试", desc="纯口播",
            up_name="UP", up_uid=1, duration=180, pubdate=0, tid=21, tname="日常",
        )
        track = SubtitleTrack(
            items=[RawSubtitleItem(i * 6.0, i * 6.0 + 5.0, f"第{i}句口播测试内容足够字数") for i in range(25)],
            source="official",
        )
        fake_client = FakeBiliClient(meta, track=track, delay=0.12)
        orch._bili_client = fake_client
        orch._bili_client_sig = ("S1", "J1", "U1")

        exec_count = 0
        orig_exec = orch._execute_pipeline

        async def _counted_exec(*args, **kwargs):
            nonlocal exec_count
            exec_count += 1
            await asyncio.sleep(0.12)
            return await orig_exec(*args, **kwargs)

        orch._execute_pipeline = _counted_exec
        try:
            r_a, r_b = await asyncio.gather(
                orch.process_video(ActiveJob(time.monotonic(), "init"), meta.bvid),
                orch.process_video(ActiveJob(time.monotonic(), "init"), meta.bvid),
            )
            assert exec_count == 1, f"Single-Flight 应只执行 1 次，实际 {exec_count}"
            assert r_a.digest == r_b.digest
            assert not orch._inflight

            # 8c: 取消安全：leader 被取消后，_inflight 清理干净且后续重试正常成功
            entered = asyncio.Event()

            async def _cancelable_exec(*args, **kwargs):
                entered.set()
                await asyncio.sleep(5.0)
                return await orig_exec(*args, **kwargs)

            orch._execute_pipeline = _cancelable_exec
            task = asyncio.create_task(orch.process_video(ActiveJob(time.monotonic(), "init"), meta.bvid))
            await entered.wait()
            task.cancel()
            try:
                await task
                assert False, "应当抛出 CancelledError"
            except asyncio.CancelledError:
                pass
            assert not orch._inflight, f"取消后 _inflight 未清理: {orch._inflight}"

            # 恢复正常实现，后续重试立即可用
            orch._execute_pipeline = orig_exec
            res_after = await orch.process_video(ActiveJob(time.monotonic(), "init"), meta.bvid)
            assert res_after.digest and not orch._inflight
        finally:
            executor.shutdown(wait=True)
    print("  -> BiliClient 复用/重建、Single-Flight 并发合并与取消安全全部通过")


def run_all_tests():
    print("=" * 60)
    print("开始执行 v2.0 core/engine 端到端离线验证...")
    print("=" * 60)
    test_guard_manager_and_hygiene()
    test_session_store_5_video_compare_and_tools()
    test_transcript_store_cid_isolation_and_find_any()
    asyncio.run(test_subagent_runner_timebudget_degradation_and_fallback())
    asyncio.run(test_orchestrator_gameplay_dual_hud_and_comment_board())
    asyncio.run(test_orchestrator_knowledge_videoshot_and_force_no_subtitle())
    asyncio.run(test_orchestrator_asr_cache_hit_and_chunked_asr())
    asyncio.run(test_orchestrator_single_flight_cancellation_and_client_reuse())
    print("=" * 60)
    print("[PASS] All v2.0 core/engine tests passed successfully!")
    print("=" * 60)


if __name__ == "__main__":
    run_all_tests()
