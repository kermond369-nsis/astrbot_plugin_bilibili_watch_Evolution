"""端到端视频感知编排器（VideoOrchestrator）。

完整串联 v2.0 各子系统（core.bili / core.ingest / core.profiles / core.vision / core.engine）：
1. 线程安全可复用 BiliClient（按凭据签名缓存，附带 extra_cookies）；
2. 视频级结果缓存 + 取消安全（Cancellation-Safe）Single-Flight 并发合并；
3. 并发多源采集（弹幕 / 评论含附图 / 字幕与官方章节 / PBP 高能曲线），支持 force_no_subtitle 仿真；
4. 字幕可信度评估 -> 本地原文缓存复用 -> 并发分块 ASR（Semaphore=3 + AUDIO_ONLY）；
5. 多源清洗入库 + 四大内容档案门控路由（GAMEPLAY / KNOWLEDGE / SPEECH / VISUAL_MEME）；
6. 证据图编排：评论附图拼板优先（comment_board） -> 雪碧图零解码 / 单遍双区 HUD + 场景联表 -> 逐帧/雪碧图兜底；
7. 动态 TimeBudget 子代理分析与会话记忆沉淀。
"""

from __future__ import annotations

import asyncio
import functools
import json
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from astrbot.api import logger

from core.bili.api import BiliClient
from core.bili.auth import CredentialManager
from core.config import AppConfig
from core.engine.guard import ActiveJob
from core.engine.session import SessionStore
from core.engine.subagent import FALLBACK_DIGEST_MARKER, SubagentRunner
from core.engine.transcript import TranscriptLine, TranscriptRecord, TranscriptStore
from core.ingest.asr import (
    MimoASREngine,
    OpenAICompatibleASREngine,
    convert_asr_segments_to_subtitles,
    convert_asr_text_to_subtitles,
)
from core.ingest.pipeline import run_ingest_pipeline
from core.ingest.trust import assess_subtitle_trust
from core.models import (
    CleanedVideoBundle,
    EvidenceBundle,
    GatingPlan,
    RawSubtitleItem,
    RawVideoMeta,
    Sample,
    SheetInfo,
    StreamPurpose,
    SubtitleTrack,
    TimeBudget,
)
from core.profiles.classifier import classify_and_plan, is_gameplay
from core.vision.cache import cleanup_old_frames
from core.vision.compositor import (
    compose_comment_image_board,
    compose_contact_sheet,
    compose_gameplay_dual_hud_sheet,
    compose_hud_sheet,
)
from core.vision.ffmpeg import MediaExtractor, sample_stream
from core.vision.gameplay_hud import select_gameplay_event_frames
from core.vision.selector import analyze_changes, hud_interval, select_scene_times
from core.vision.videoshot import sample_videoshot

LOG = "[预知眼]"


@dataclass
class PipelineResult:
    """端到端视频分析流水线的统一返回对象。"""

    digest: str
    bundle: CleanedVideoBundle
    plan: GatingPlan
    images: list[str] = field(default_factory=list)
    evidence: EvidenceBundle | None = None
    from_cache: bool = False


class VideoOrchestrator:
    """v2.0 视频感知与证据编排核心引擎。"""

    def __init__(
        self,
        context: Any,
        cfg: AppConfig,
        data_dir: Path,
        cred_manager: CredentialManager,
        media_extractor: MediaExtractor,
        transcripts: TranscriptStore,
        session_store: SessionStore,
        subagent: SubagentRunner,
        executor: ThreadPoolExecutor,
    ) -> None:
        self.context = context
        self.cfg = cfg
        self.data_dir = Path(data_dir)
        self.cred_manager = cred_manager
        self.media_extractor = media_extractor
        self.transcripts = transcripts
        self.session_store = session_store
        self.subagent = subagent
        self.executor = executor

        self._semaphore = asyncio.Semaphore(2)
        self._client_lock = threading.Lock()
        self._bili_client: BiliClient | None = None
        self._bili_client_sig: tuple[str, str, str] | None = None
        self._video_cache: dict[str, tuple[float, PipelineResult]] = {}
        self._inflight: dict[str, asyncio.Future] = {}

    # -----------------------------------------------------------------
    # 生命周期、配置刷新与客户端缓存
    # -----------------------------------------------------------------

    def update_config(
        self,
        cfg: AppConfig,
        media_extractor: MediaExtractor | None = None,
    ) -> None:
        self.cfg = cfg
        if media_extractor is not None:
            self.media_extractor = media_extractor
        if self.subagent is not None:
            self.subagent.update_config(cfg)
        self.clear_client_cache()

    def clear_client_cache(self) -> None:
        with self._client_lock:
            self._bili_client = None
            self._bili_client_sig = None

    def invalidate_client(self) -> None:
        """热重载/凭据变更时供 Web API 调用的线程安全客户端缓存失效入口。"""
        self.clear_client_cache()

    def clear_caches(self) -> None:
        self._video_cache.clear()
        self._inflight.clear()

    def get_bili_client(self) -> BiliClient:
        """线程安全复用 BiliClient，按 (sessdata, bili_jct, dedeuserid) 签名懒重建。"""
        sessdata = (self.cred_manager.get_sessdata() or self.cfg.sessdata or "").strip()
        bili_jct = (self.cred_manager.get_bili_jct() or "").strip()
        dedeuserid = (self.cred_manager.get_dedeuserid() or "").strip()
        sig = (sessdata, bili_jct, dedeuserid)

        with self._client_lock:
            if self._bili_client is not None and self._bili_client_sig == sig:
                return self._bili_client
            extra = self.cred_manager.as_cookie_dict()
            self._bili_client = BiliClient(
                sessdata=sessdata,
                extra_cookies=extra or None,
            )
            self._bili_client_sig = sig
            return self._bili_client

    async def _run_in_pool(self, func, *args, **kwargs):
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(
            self.executor,
            functools.partial(func, *args, **kwargs),
        )

    @staticmethod
    def _cache_key(meta: RawVideoMeta) -> str:
        return f"{meta.bvid}_{meta.cid}"

    @staticmethod
    def _flight_key(
        bvid: str,
        cid: int,
        question: str,
        gameplay_mode: str,
        hybrid_enabled: bool,
        force_no_subtitle: bool,
    ) -> str:
        q_norm = re.sub(r"\s+", " ", (question or "").strip()).lower()
        return (
            f"{(bvid or '').upper()}|{int(cid or 0)}|{q_norm}|"
            f"{(gameplay_mode or 'auto').strip().lower()}|{int(bool(hybrid_enabled))}|"
            f"{int(bool(force_no_subtitle))}"
        )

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

    def _get_asr_engine(self):
        provider = (self.cfg.asr_provider or "none").strip().lower()
        if provider == "mimo":
            key = (self.cfg.mimo_api_key or "").strip()
            return MimoASREngine(api_key=key, base_url=self.cfg.mimo_base_url) if key else None
        if provider == "siliconflow":
            key = (self.cfg.siliconflow_api_key or "").strip()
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

    # -----------------------------------------------------------------
    # 主入口：缓存 + 取消安全 Single-Flight
    # -----------------------------------------------------------------

    async def process_video(
        self,
        job: ActiveJob,
        ref: str,
        umo: str = "",
        *,
        question: str = "",
        force_no_subtitle: bool = False,
        budget: TimeBudget | None = None,
    ) -> PipelineResult:
        """端到端处理单个 B 站视频，含视频级缓存与取消安全 Single-Flight。"""
        active_budget = budget if budget is not None else TimeBudget()
        client = self.get_bili_client()

        # Step 1: 获取视频元信息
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
            force_no_subtitle,
        )
        ttl_sec = max(0, int(self.cfg.video_cache_ttl_minutes or 0)) * 60
        self._prune_video_cache(ttl_sec)
        if ttl_sec > 0 and not force_no_subtitle:
            cached = self._video_cache.get(flight_key)
            if cached is not None and time.monotonic() - cached[0] <= ttl_sec:
                base = cached[1]
                logger.info(f"{LOG} 命中视频级缓存 ({meta.bvid} cid={meta.cid})")
                hit = PipelineResult(
                    digest=base.digest,
                    bundle=base.bundle,
                    plan=base.plan,
                    images=list(base.images),
                    evidence=base.evidence,
                    from_cache=True,
                )
                if umo and self.session_store is not None and hit.digest:
                    self.session_store.put(umo, hit.bundle, hit.digest, frame_paths=hit.images)
                return hit

        existing = self._inflight.get(flight_key)
        if existing is not None:
            job.stage = "等待同视频并发任务"
            logger.info(f"{LOG} Single-Flight 合并并发请求 ({flight_key})")
            shared: PipelineResult = await asyncio.shield(existing)
            res = PipelineResult(
                digest=shared.digest,
                bundle=shared.bundle,
                plan=shared.plan,
                images=list(shared.images),
                evidence=shared.evidence,
                from_cache=shared.from_cache,
            )
            if umo and self.session_store is not None and res.digest:
                self.session_store.put(umo, res.bundle, res.digest, frame_paths=res.images)
            return res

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
                result = await self._execute_pipeline(
                    job,
                    client,
                    meta,
                    umo=umo,
                    question=question,
                    force_no_subtitle=force_no_subtitle,
                    budget=active_budget,
                )

            if (
                ttl_sec > 0
                and not force_no_subtitle
                and result.digest
                and not result.digest.startswith(("（", FALLBACK_DIGEST_MARKER))
            ):
                self._video_cache[flight_key] = (
                    time.monotonic(),
                    PipelineResult(
                        digest=result.digest,
                        bundle=result.bundle,
                        plan=result.plan,
                        images=list(result.images),
                        evidence=result.evidence,
                        from_cache=False,
                    ),
                )
                self._prune_video_cache(ttl_sec)

            if umo and self.session_store is not None and result.digest:
                self.session_store.put(
                    umo,
                    result.bundle,
                    result.digest,
                    frame_paths=list(result.images),
                )

            if not future.done():
                future.set_result(result)
            return result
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

    # -----------------------------------------------------------------
    # 核心 7 步流水线
    # -----------------------------------------------------------------

    async def _execute_pipeline(
        self,
        job: ActiveJob,
        client: BiliClient,
        meta: RawVideoMeta,
        *,
        umo: str = "",
        question: str = "",
        force_no_subtitle: bool = False,
        budget: TimeBudget,
    ) -> PipelineResult:
        # Step 2: 并发拉取弹幕、评论（含附图）、字幕与官方章节、PBP 高能曲线
        job.stage = "抓取弹幕/评论/字幕/高能曲线"

        async def _fetch_player_extras():
            if force_no_subtitle:
                return SubtitleTrack(), []
            return await self._run_in_pool(client.get_player_extras, meta.bvid, meta.cid)

        danmaku_list, comments, player_extras, pbp_data = await asyncio.gather(
            self._run_in_pool(client.get_danmaku, meta.cid),
            self._run_in_pool(client.get_comments, meta.aid, 40),
            _fetch_player_extras(),
            self._run_in_pool(client.get_pbp, meta.cid),
        )
        track, view_points = player_extras
        if force_no_subtitle:
            track = SubtitleTrack()

        # Step 3: 字幕可信度预检 -> 优先本地缓存 -> ASR 并发分块兜底
        trust = assess_subtitle_trust(track, meta, comments)
        extra_text = " ".join(c.content for c in comments[:10])[:800]
        if not force_no_subtitle and (not track.items or not trust.usable):
            cached_transcript = await self._run_in_pool(
                self.transcripts.get, meta.bvid, meta.cid
            )
            if (
                cached_transcript is not None
                and cached_transcript.trust != "suspect"
                and cached_transcript.lines
            ):
                logger.info(
                    f"{LOG} 复用本地原文缓存 ({meta.bvid} cid={meta.cid}，"
                    f"{len(cached_transcript.lines)} 句)，跳过 ASR"
                )
                track = SubtitleTrack(
                    items=[
                        RawSubtitleItem(start=line.start, end=line.end, content=line.text)
                        for line in cached_transcript.lines
                    ],
                    source=cached_transcript.source or "asr",
                    lang="cached",
                )
            elif (self.cfg.asr_provider or "none").strip().lower() != "none":
                job.stage = "音轨分块与ASR转录"
                audio_stream = await self._run_in_pool(
                    client.get_stream_info,
                    meta.bvid,
                    meta.cid,
                    purpose=StreamPurpose.AUDIO_ONLY,
                )
                asr_track = await self._run_asr(
                    job, meta, audio_stream, client.media_headers()
                )
                if asr_track.ok:
                    track = asr_track

        # Step 4: 清洗入库 + 初步游戏实况提示（避免非游戏视频评论区噪声污染 axis_comments）
        job.stage = "智能降噪与清洗"
        pinned_text = next((c.content for c in comments if c.pinned), "")
        prelim_words = sum(len(item.content or "") for item in track.items)
        prelim_wpm = (
            prelim_words / max(0.5, max(1, int(meta.duration or 0)) / 60.0)
            if prelim_words > 0
            else 0.0
        )
        prelim_cov = (
            min(
                1.0,
                sum(max(0.0, item.end - item.start) for item in track.items)
                / max(1, int(meta.duration or 0)),
            )
            if prelim_words > 0
            else 0.0
        )
        prelim_gp = is_gameplay(
            meta,
            pinned_text=pinned_text,
            mode=self.cfg.gameplay_mode,
            wpm=prelim_wpm,
            subtitle_cov=prelim_cov,
        )

        bundle = run_ingest_pipeline(
            meta,
            track.items,
            comments,
            danmaku_list,
            subtitle_track=track,
            view_points=view_points,
            pbp_data=pbp_data,
            extra_text=extra_text,
            is_gameplay_hint=prelim_gp,
        )
        await self._save_transcript(bundle, umo=umo)

        # Step 5: 四大内容大类精准分类与门控规划
        plan = classify_and_plan(
            bundle,
            self.cfg.hud_sheet_max,
            question=question,
            hybrid_enabled=self.cfg.hybrid_visual_enabled,
            gameplay_mode=self.cfg.gameplay_mode,
        )
        bundle.gameplay = plan.gameplay
        logger.info(
            f"{LOG} 门控决策 -> 类别: {plan.category.value} | 模式: {plan.mode.value} "
            f"| 流档位: {plan.stream_purpose.value} | 理由: {plan.reason}"
        )

        # Step 6: 视觉与评论附图证据采集
        evidence: EvidenceBundle | None = None
        images: list[str] = []
        if plan.need_frames or (plan.include_comment_images and bundle.comment_images):
            evidence, images = await self._collect_all_evidence(job, client, bundle, plan)

        # Step 7: 子代理提炼结构化分析报告（动态 TimeBudget + 降级兜底）
        job.stage = "提炼结构化分析报告"
        digest = await self.subagent.analyze(
            bundle,
            plan,
            evidence,
            images,
            question=question,
            umo=umo,
            budget=budget,
        )
        return PipelineResult(
            digest=digest,
            bundle=bundle,
            plan=plan,
            images=images,
            evidence=evidence,
            from_cache=False,
        )

    # -----------------------------------------------------------------
    # 原文落盘与并发分块 ASR
    # -----------------------------------------------------------------

    async def _save_transcript(self, bundle: CleanedVideoBundle, *, umo: str = "") -> None:
        track = bundle.subtitle_track
        if track is None or not track.items:
            return
        trust_level = bundle.subtitle_trust.level if bundle.subtitle_trust else "none"
        record = TranscriptRecord(
            bvid=bundle.meta.bvid,
            cid=bundle.meta.cid,
            title=bundle.meta.title,
            source=track.source,
            trust=trust_level,
            duration=float(bundle.meta.duration),
            lines=[
                TranscriptLine(start=item.start, end=item.end, text=item.content)
                for item in track.items
            ],
            origins=[umo] if umo else [],
        )
        try:
            await self._run_in_pool(self.transcripts.save, record, bundle.meta.cid)
        except Exception as exc:
            logger.warning(f"{LOG} 原文缓存写入失败(不影响主流程): {exc}")

    async def _run_asr(
        self,
        job: ActiveJob,
        meta: RawVideoMeta,
        stream_info: Any,
        headers: dict[str, str] | None = None,
    ) -> SubtitleTrack:
        """并发分块 ASR 转录（Semaphore=3，优先真实 segments 时间戳与领域隔离术语表）。"""
        engine = self._get_asr_engine()
        if engine is None or stream_info is None or not getattr(stream_info, "audio_url", None):
            return SubtitleTrack()

        hdrs = headers or {}
        total = max(0, min(int(meta.duration or 0), int(self.cfg.asr_max_seconds or 1800)))
        if total <= 0:
            return SubtitleTrack()
        chunk = max(60, min(int(self.cfg.asr_chunk_seconds or 300), 600))

        referer = hdrs.get("Referer", "https://www.bilibili.com/")
        user_agent = hdrs.get("User-Agent", "")
        cookie = hdrs.get("Cookie", "")
        cache_key = self._cache_key(meta)
        domain_hints = f"{meta.title} {' '.join(meta.tags or [])}".strip()

        cache_dir = self.data_dir / "cache"
        cache_dir.mkdir(parents=True, exist_ok=True)
        full_file = cache_dir / f"asr_{cache_key}_full.mp3"
        use_full = False

        if total > chunk:
            full_file.unlink(missing_ok=True)
            job.stage = "整段抽取音频"
            use_full = await self._run_in_pool(
                self.media_extractor.extract_asr_audio,
                stream_info.audio_url,
                full_file,
                int(total),
                0.0,
                referer,
                user_agent,
                cookie,
                timeout=180,
            )

        asr_sem = asyncio.Semaphore(3)
        chunk_offsets = list(range(0, total, chunk))
        items: list[RawSubtitleItem] = []
        failures = 0

        async def _transcribe_chunk(offset: int) -> tuple[int, list[RawSubtitleItem], bool]:
            duration = min(chunk, total - offset)
            chunk_file = cache_dir / f"asr_{cache_key}_{offset}.mp3"
            async with asr_sem:
                if use_full:
                    ok = await self._run_in_pool(
                        self.media_extractor.slice_audio,
                        full_file,
                        chunk_file,
                        float(offset),
                        int(duration),
                    )
                    if not ok:
                        ok = await self._run_in_pool(
                            self.media_extractor.extract_asr_audio,
                            stream_info.audio_url,
                            chunk_file,
                            int(duration),
                            float(offset),
                            referer,
                            user_agent,
                            cookie,
                            timeout=120,
                        )
                else:
                    ok = await self._run_in_pool(
                        self.media_extractor.extract_asr_audio,
                        stream_info.audio_url,
                        chunk_file,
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
                    audio_bytes = chunk_file.read_bytes()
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
                    chunk_file.unlink(missing_ok=True)

                segments = getattr(asr_res, "segments", None) or []
                if segments:
                    chunk_items = convert_asr_segments_to_subtitles(
                        segments,
                        offset=float(offset),
                        domain_hints=domain_hints,
                    )
                    if chunk_items:
                        return offset, chunk_items, False

                text = str(getattr(asr_res, "text", "") or "").strip()
                if not text:
                    return offset, [], False
                chunk_items = [
                    RawSubtitleItem(
                        start=round(item.start + offset, 2),
                        end=round(item.end + offset, 2),
                        content=item.content,
                    )
                    for item in convert_asr_text_to_subtitles(
                        text,
                        float(duration),
                        domain_hints=domain_hints,
                    )
                ]
                return offset, chunk_items, False

        try:
            results = await asyncio.gather(*(_transcribe_chunk(off) for off in chunk_offsets))
            results.sort(key=lambda r: r[0])
            for _off, chunk_items, failed in results:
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

    # -----------------------------------------------------------------
    # Step 6: 评论附图拼板 + 雪碧图 / 双区 HUD / 场景联表
    # -----------------------------------------------------------------

    async def _collect_comment_boards(
        self,
        client: BiliClient,
        bundle: CleanedVideoBundle,
        plan: GatingPlan,
        workdir: Path,
    ) -> tuple[list[SheetInfo], list[str], int]:
        """下载精选置顶/高赞评论附图并合成高清单板（排在所有视觉证据最前）。"""
        if not plan.include_comment_images or not bundle.comment_images:
            return [], [], 0

        limit = max(1, int(plan.max_comment_images or 6))
        candidates = list(bundle.comment_images[:limit])
        img_dir = workdir / "comment_imgs"
        img_dir.mkdir(parents=True, exist_ok=True)

        labeled_paths: list[tuple[Path, str]] = []
        for idx, cimg in enumerate(candidates, start=1):
            url = str(getattr(cimg, "url", "") or "").strip()
            if url.startswith("//"):
                url = "https:" + url
            if not url.startswith(("http://", "https://")):
                continue
            try:
                raw = await self._run_in_pool(client.request_raw, url)
            except Exception as exc:
                logger.warning(f"{LOG} 下载评论附图失败 ({url}): {exc}")
                continue
            if not raw:
                continue

            ext = Path(urlparse(url).path).suffix.lower()
            if ext not in (".jpg", ".jpeg", ".png", ".webp"):
                ext = ".jpg"
            local_path = img_dir / f"cimg_{idx:02d}{ext}"
            try:
                local_path.write_bytes(raw)
            except Exception as exc:
                logger.warning(f"{LOG} 保存评论附图失败: {exc}")
                continue

            cimg.local_path = local_path
            prefix = "UP置顶" if cimg.pinned else "精选评论"
            author = f"@{cimg.author}" if cimg.author else ""
            label = f"{prefix} {author}".strip()
            labeled_paths.append((local_path, label))

        if not labeled_paths:
            return [], [], 0

        per_board = 6
        board_paths = await self._run_in_pool(
            compose_comment_image_board,
            labeled_paths,
            workdir / "comment_board.jpg",
            per_board,
        )
        if not board_paths:
            return [], [], 0

        sheets: list[SheetInfo] = []
        images: list[str] = []
        remaining = len(labeled_paths)
        for board_no, path in enumerate(board_paths, start=1):
            chunk_cells = min(per_board, max(1, remaining))
            remaining = max(0, remaining - chunk_cells)
            images.append(str(path))
            sheets.append(
                SheetInfo(
                    index=len(images),
                    kind="comment_board",
                    cells=chunk_cells,
                    sheet_no=board_no,
                    label="UP主置顶/精选评论附图",
                )
            )
        return sheets, images, len(labeled_paths)

    async def _append_videoshot_sheets(
        self,
        client: BiliClient,
        meta: RawVideoMeta,
        workdir: Path,
        target_count: int,
        anchor_times: list[float] | None,
        start_index: int,
        note_prefix: str = "B站原生雪碧图采样（零视频流解码）",
    ) -> tuple[list[SheetInfo], list[str], list[float], str]:
        """拉取 B 站原生 videoshot 并合成 3x2 场景联表。"""
        shot = await self._run_in_pool(client.get_videoshot, meta.bvid, meta.cid)
        if not shot or not getattr(shot, "ok", False):
            return [], [], [], ""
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
            logger.warning(f"{LOG} videoshot 未产出有效帧: {sampling.error}")
            return [], [], [], ""

        chosen = sampling.thumbs
        sheets: list[SheetInfo] = []
        images: list[str] = []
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
                    index=start_index + len(images),
                    kind="scene",
                    start=group[0].time,
                    end=group[-1].time,
                    cells=len(group),
                    sheet_no=sheet_no,
                )
            )
        if not images:
            return [], [], [], ""
        note = f"{note_prefix}，共 {len(chosen)} 帧"
        return sheets, images, [s.time for s in chosen], note

    async def _upgrade_keyframes_720p(
        self,
        client: BiliClient,
        meta: RawVideoMeta,
        workdir: Path,
        timestamps: list[float],
        start_index: int,
    ) -> tuple[list[SheetInfo], list[str], list[float], str]:
        """对长知识/评测视频的关键时间戳并发 Range-Seek 720P 清晰帧，替代低清 480×270 雪碧图。"""
        clean_ts = sorted(
            {round(float(t), 1) for t in timestamps if 0.0 < float(t) < max(1.0, float(meta.duration))}
        )[:12]
        if len(clean_ts) < 3:
            return [], [], [], ""

        stream_info = await self._run_in_pool(
            client.get_stream_info,
            meta.bvid,
            meta.cid,
            purpose=StreamPurpose.FAST_720P,
        )
        if stream_info is None or not getattr(stream_info, "ok", False):
            return [], [], [], ""

        headers = client.media_headers()
        referer = headers.get("Referer", "https://www.bilibili.com/")
        ua = headers.get("User-Agent", "")
        cookie = headers.get("Cookie", "")
        sharp_dir = workdir / "sharp"
        sharp_dir.mkdir(parents=True, exist_ok=True)

        sem = asyncio.Semaphore(4)

        async def _seek_one(idx: int, ts: float) -> tuple[int, Path | None, float]:
            sub_dir = sharp_dir / f"t_{idx:02d}"
            async with sem:
                pairs = await self._run_in_pool(
                    self.media_extractor.extract_frames,
                    stream_info.video_url,
                    [ts],
                    sub_dir,
                    720,
                    referer,
                    ua,
                    cookie,
                )
            if pairs:
                return idx, pairs[0][0], pairs[0][1]
            return idx, None, ts

        results = await asyncio.gather(*(_seek_one(i, ts) for i, ts in enumerate(clean_ts, start=1)))
        samples: list[Sample] = []
        for idx, path, ts in sorted(results, key=lambda x: x[0]):
            if path is not None and path.exists():
                samples.append(Sample(index=len(samples) + 1, time=ts, thumb=path))

        if len(samples) < max(3, len(clean_ts) // 2):
            return [], [], [], ""

        sheets: list[SheetInfo] = []
        images: list[str] = []
        for sheet_no, start in enumerate(range(0, len(samples), 6), start=1):
            group = samples[start : start + 6]
            path = await self._run_in_pool(
                compose_contact_sheet,
                group,
                workdir / f"sharp_sheet_{sheet_no:02d}.jpg",
            )
            if not path:
                continue
            images.append(str(path))
            sheets.append(
                SheetInfo(
                    index=start_index + len(images),
                    kind="scene",
                    start=group[0].time,
                    end=group[-1].time,
                    cells=len(group),
                    sheet_no=sheet_no,
                )
            )
        if not images:
            return [], [], [], ""
        try:
            meta_payload = {
                "source": "sharp_720p",
                "duration": float(meta.duration or 0),
                "frames": [
                    {
                        "file": str(s.thumb.relative_to(sharp_dir)).replace("\\", "/"),
                        "time": s.time,
                    }
                    for s in samples
                    if s.thumb is not None
                ],
            }
            (sharp_dir / "sharp_meta.json").write_text(
                json.dumps(meta_payload, ensure_ascii=False),
                encoding="utf-8",
            )
        except Exception:
            pass
        note = f"长片关键点 720P 清晰帧增强（Range-Seek），共 {len(samples)} 帧"
        return sheets, images, [s.time for s in samples], note

    async def _append_fallback_frames(
        self,
        client: BiliClient,
        workdir: Path,
        meta: RawVideoMeta,
        plan: GatingPlan,
        stream_info: Any,
        headers: dict[str, str],
        start_index: int,
    ) -> tuple[list[SheetInfo], list[str], list[float], str]:
        """单次解码不可用时的兜底：逐点截帧（携带 Cookie）-> videoshot 最终兜底。"""
        timestamps = [
            t for t in (plan.target_frame_timestamps or [])[:12] if 0 < t < max(1, meta.duration)
        ]
        if timestamps and stream_info is not None and getattr(stream_info, "ok", False):
            frames = await self._run_in_pool(
                self.media_extractor.extract_frames,
                stream_info.video_url,
                timestamps,
                workdir / "fallback",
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
                    compose_contact_sheet,
                    samples,
                    workdir / "scene_fallback.jpg",
                )
                if path:
                    return (
                        [
                            SheetInfo(
                                index=start_index + 1,
                                kind="scene",
                                start=samples[0].time,
                                end=samples[-1].time,
                                cells=len(samples),
                                sheet_no=1,
                            )
                        ],
                        [str(path)],
                        [s.time for s in samples],
                        "逐点截帧兜底（未启用单次解码采样）",
                    )

        return await self._append_videoshot_sheets(
            client,
            meta,
            workdir,
            plan.target_frame_count or 6,
            plan.anchor_timestamps or None,
            start_index,
            note_prefix="逐点截帧失败，降级为 B站雪碧图采样",
        )

    async def _collect_all_evidence(
        self,
        job: ActiveJob,
        client: BiliClient,
        bundle: CleanedVideoBundle,
        plan: GatingPlan,
    ) -> tuple[EvidenceBundle | None, list[str]]:
        """编排全部视觉证据：comment_board -> dual_hud/hud -> scene。"""
        meta = bundle.meta
        workdir = self.data_dir / "frames" / self._cache_key(meta)
        workdir.mkdir(parents=True, exist_ok=True)

        sheets: list[SheetInfo] = []
        images: list[str] = []
        frame_times: list[float] = []
        hud_interval_val = 0.0
        notes: list[str] = []
        comment_image_count = 0

        # (a) 评论附图拼板优先（UP主置顶练度/配装/参数表）
        if plan.include_comment_images and bundle.comment_images:
            job.stage = "拼装评论附图板"
            c_sheets, c_imgs, c_count = await self._collect_comment_boards(
                client, bundle, plan, workdir
            )
            if c_sheets and c_imgs:
                sheets.extend(c_sheets)
                images.extend(c_imgs)
                comment_image_count = c_count
                notes.append(f"评论附图拼板 {len(c_imgs)} 张（含 {c_count} 张精选原图）")

        # (b) 视频画面帧采集
        if plan.need_frames:
            visual_done = False

            # b1: 优先 videoshot（KNOWLEDGE 零解码快路径；长知识片 >600s 并发 720P 关键帧增强防小字识错）
            if plan.prefer_videoshot:
                job.stage = "拉取雪碧图轻采样"
                vs_sheets, vs_imgs, vs_times, vs_note = await self._append_videoshot_sheets(
                    client,
                    meta,
                    workdir,
                    plan.target_frame_count or 6,
                    plan.anchor_timestamps or None,
                    start_index=len(images),
                )
                sharp_upgraded = False
                if int(meta.duration or 0) > 600 and (vs_times or plan.target_frame_timestamps):
                    job.stage = "长片关键点 720P 清晰帧增强"
                    try:
                        sh_sheets, sh_imgs, sh_times, sh_note = await self._upgrade_keyframes_720p(
                            client,
                            meta,
                            workdir,
                            vs_times or list(plan.target_frame_timestamps),
                            start_index=len(images),
                        )
                        if sh_sheets and sh_imgs:
                            sheets.extend(sh_sheets)
                            images.extend(sh_imgs)
                            frame_times = sh_times
                            if sh_note:
                                notes.append(sh_note)
                            visual_done = True
                            sharp_upgraded = True
                    except Exception as exc:
                        logger.warning(f"{LOG} 长片 720P 清晰帧增强失败，回退雪碧图: {exc}")

                if not sharp_upgraded:
                    if vs_sheets and vs_imgs:
                        sheets.extend(vs_sheets)
                        images.extend(vs_imgs)
                        frame_times = vs_times
                        if vs_note:
                            notes.append(vs_note)
                        visual_done = True
                    else:
                        logger.info(f"{LOG} videoshot 不可用，回退视频流采样")

            # b2: 视频流采样（GAMEPLAY SHARP_1080P30 / VISUAL_MEME FAST_720P / videoshot 回退）
            if not visual_done:
                stream_info = await self._run_in_pool(
                    client.get_stream_info,
                    meta.bvid,
                    meta.cid,
                    purpose=plan.stream_purpose,
                )
                if stream_info is None or not getattr(stream_info, "ok", False):
                    logger.warning(f"{LOG} 无可用视频流，尝试 videoshot 兜底")
                    if not plan.prefer_videoshot:
                        vs_sheets, vs_imgs, vs_times, vs_note = await self._append_videoshot_sheets(
                            client,
                            meta,
                            workdir,
                            plan.target_frame_count or 6,
                            plan.anchor_timestamps or None,
                            start_index=len(images),
                            note_prefix="视频流不可用，降级为 B站雪碧图采样",
                        )
                        if vs_sheets and vs_imgs:
                            sheets.extend(vs_sheets)
                            images.extend(vs_imgs)
                            frame_times = vs_times
                            if vs_note:
                                notes.append(vs_note)
                else:
                    headers = client.media_headers()
                    portrait = bool(
                        stream_info.width > 0 and stream_info.height > stream_info.width
                    )
                    max_hud_sheets = max(1, int(plan.hud_max_sheets or self.cfg.hud_sheet_max or 6))
                    hud_gap = (
                        hud_interval(
                            meta.duration,
                            max_hud_sheets,
                            36 if plan.need_dual_hud else 32,
                        )
                        if plan.need_hud
                        else 0.0
                    )
                    job.stage = (
                        "单次解码采样（场景 + 顶底双区 HUD）"
                        if plan.need_dual_hud
                        else "单次解码采样"
                    )
                    sampling = await self._run_in_pool(
                        functools.partial(
                            sample_stream,
                            stream_info.video_url,
                            float(meta.duration),
                            workdir,
                            self.media_extractor.get_ffmpeg_exe(),
                            headers.get("Referer", "https://www.bilibili.com/"),
                            headers.get("User-Agent", ""),
                            headers.get("Cookie", ""),
                            None,
                            hud_gap,
                            portrait=portrait,
                            dual_hud=bool(plan.need_dual_hud),
                            source_width=int(stream_info.width or 0),
                            source_height=int(stream_info.height or 0),
                        )
                    )
                    if not sampling.ok:
                        logger.warning(f"{LOG} 单次解码采样失败，回退逐点截帧: {sampling.error}")
                        fb_sheets, fb_imgs, fb_times, fb_note = await self._append_fallback_frames(
                            client,
                            workdir,
                            meta,
                            plan,
                            stream_info,
                            headers,
                            start_index=len(images),
                        )
                        if fb_sheets and fb_imgs:
                            sheets.extend(fb_sheets)
                            images.extend(fb_imgs)
                            frame_times = fb_times
                            if fb_note:
                                notes.append(fb_note)
                    else:
                        # Gameplay HUD 时间带（排在场景联表前，紧跟评论附图板后）
                        if plan.need_hud and sampling.huds:
                            hud_interval_val = sampling.hud_interval
                            has_dual = bool(
                                plan.need_dual_hud
                                and any(s.hud_top is not None for s in sampling.huds)
                            )
                            if has_dual:
                                job.stage = "筛选游戏事件帧并拼装双区 HUD"
                                max_frames = max_hud_sheets * 18
                                event_huds = await self._run_in_pool(
                                    select_gameplay_event_frames,
                                    sampling.huds,
                                    max_frames,
                                    float(meta.duration),
                                )
                                if not event_huds:
                                    event_huds = list(sampling.huds[:max_frames])
                                for sheet_no, start in enumerate(
                                    range(0, len(event_huds), 18), start=1
                                ):
                                    group = event_huds[start : start + 18]
                                    path = await self._run_in_pool(
                                        compose_gameplay_dual_hud_sheet,
                                        group,
                                        workdir / f"dual_hud_{sheet_no:02d}.jpg",
                                        portrait=portrait,
                                    )
                                    if not path:
                                        continue
                                    images.append(str(path))
                                    sheets.append(
                                        SheetInfo(
                                            index=len(images),
                                            kind="dual_hud",
                                            start=group[0].time,
                                            end=group[-1].time,
                                            cells=len(group),
                                            interval=sampling.hud_interval,
                                            sheet_no=sheet_no,
                                        )
                                    )
                            else:
                                job.stage = "拼装底栏 HUD 时间带"
                                for sheet_no, start in enumerate(
                                    range(0, len(sampling.huds), 32), start=1
                                ):
                                    group = sampling.huds[start : start + 32]
                                    path = await self._run_in_pool(
                                        compose_hud_sheet,
                                        group,
                                        workdir / f"hud_{sheet_no:02d}.jpg",
                                        portrait=portrait,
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

                        # 场景联表
                        thumbs = [s for s in sampling.thumbs if s.thumb is not None]
                        if thumbs:
                            job.stage = "编排场景联表"
                            changes, brightness = await self._run_in_pool(
                                analyze_changes,
                                [s.thumb for s in thumbs],
                            )
                            selection = select_scene_times(
                                [s.time for s in thumbs],
                                changes,
                                min(
                                    plan.target_frame_count or 12,
                                    max(1, int(self.cfg.frame_budget_cap or 36)),
                                ),
                                meta.duration,
                                brightness=brightness,
                                anchor_times=plan.anchor_timestamps or None,
                            )
                            by_time = {round(s.time, 1): s for s in thumbs}
                            chosen: list[Sample] = []
                            for ts in selection.times:
                                sample = by_time.get(round(ts, 1))
                                if sample is None:
                                    sample = min(thumbs, key=lambda s: abs(s.time - ts))
                                chosen.append(sample)

                            for sheet_no, start in enumerate(range(0, len(chosen), 6), start=1):
                                group = chosen[start : start + 6]
                                path = await self._run_in_pool(
                                    compose_contact_sheet,
                                    group,
                                    workdir / f"scene_{sheet_no:02d}.jpg",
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
                            frame_times = [s.time for s in chosen]

                        notes.append(
                            f"缩略图 {sampling.thumb_count} 张（{sampling.thumb_fps:.2f} fps），"
                            f"HUD 裁片 {sampling.hud_count} 张"
                        )

        cleanup_old_frames(
            self.data_dir / "frames",
            self._cache_key(meta),
            max_dirs=max(2, int(self.cfg.keep_frame_dirs or 6)),
        )
        if not images or not sheets:
            return None, []
        return (
            EvidenceBundle(
                sheets=sheets,
                frame_times=frame_times,
                hud_interval=hud_interval_val,
                sample_note="；".join(notes),
                comment_image_count=comment_image_count,
            ),
            images,
        )


__all__ = [
    "PipelineResult",
    "VideoOrchestrator",
]
