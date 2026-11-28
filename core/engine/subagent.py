"""视觉/文本子代理调用器（SubagentRunner）。

职责：
1. 按优先级解析 Provider：`cfg.vision_provider_id` -> 全局默认模型 -> 会话当前模型；
2. 基于 `TimeBudget` 动态约束每次子代理调用超时，避免碰撞 AstrBot 300s 硬超时；
3. 图像超限/失败时按 `fallback_image_indices` 阶梯降级（保留 comment_board + dual_hud/hud + scene -> 纯文本）；
4. 全部调用失败或超时时，产出干净的原始结构化兜底摘要，绝不返回无意义短报错。
"""

from __future__ import annotations

import asyncio
import time
from typing import Any, Sequence

from astrbot.api import logger

from core.config import AppConfig
from core.models import (
    CleanedVideoBundle,
    EvidenceBundle,
    GatingPlan,
    TimeBudget,
)
from core.profiles.prompts import (
    build_analysis_input,
    fallback_image_indices,
    normalize_quotes,
    pick_system_prompt,
)

LOG = "[预知眼]"
FALLBACK_DIGEST_MARKER = "【子代理暂不可用，以下为已抓取的原始结构化材料】"


def _format_time(seconds: float) -> str:
    total = max(0, int(seconds))
    minutes, sec = divmod(total, 60)
    hours, minutes = divmod(minutes, 60)
    if hours:
        return f"{hours:02d}:{minutes:02d}:{sec:02d}"
    return f"{minutes:02d}:{sec:02d}"


def build_fallback_digest(
    bundle: CleanedVideoBundle,
    plan: GatingPlan | None = None,
    *,
    question: str = "",
    reason: str = "",
) -> str:
    """当所有子代理调用失败/超时时，基于已抓取的纯净数据组装可读的事实兜底摘要。"""
    meta = bundle.meta
    lines: list[str] = [FALLBACK_DIGEST_MARKER]
    if reason:
        lines.append(f"说明：视觉/文本子代理暂未返回有效结果（{normalize_quotes(reason[:160])}）。")

    tags = "、".join(meta.tags[:10]) if meta.tags else "无"
    mode_info = (
        f"分类：{plan.category.value} / 模式：{plan.mode.value}"
        if plan is not None
        else "分类：未知"
    )
    lines.extend(
        [
            "",
            "## 📌 视频基本信息",
            f"- 标题：{normalize_quotes(meta.title)}（{meta.bvid}）",
            f"- UP主：{normalize_quotes(meta.up_name)}（UID {meta.up_uid}）｜时长：{_format_time(meta.duration)}",
            f"- 分区：{meta.tname or '未知'}｜标签：{tags}｜{mode_info}",
        ]
    )

    if bundle.clean_desc:
        desc_excerpt = normalize_quotes(bundle.clean_desc.strip())
        if len(desc_excerpt) > 400:
            desc_excerpt = desc_excerpt[:400] + "…"
        lines.append(f"- 简介摘录：{desc_excerpt}")

    if bundle.timestamps_outline:
        lines.extend(["", "## ⏱️ 时间戳目录"])
        for item in bundle.timestamps_outline[:20]:
            lines.append(f"- [{_format_time(item.seconds)}] {normalize_quotes(item.title)}")

    if bundle.pinned_comment or bundle.linked_bvids:
        lines.extend(["", "## 📋 UP主置顶说明"])
        if bundle.pinned_comment and bundle.pinned_comment.content:
            pinned_text = normalize_quotes(bundle.pinned_comment.content.strip())
            if len(pinned_text) > 600:
                pinned_text = pinned_text[:600] + "…"
            lines.append(pinned_text)
        if bundle.linked_bvids:
            lines.append(f"- 关联参考视频：{'、'.join(bundle.linked_bvids)}")

    non_sponsor_subs = [p for p in (bundle.subtitles or []) if not getattr(p, "is_sponsor", False)]
    if non_sponsor_subs:
        lines.extend(["", "## 📝 原文字幕摘录"])
        budget_chars = 1800
        used_chars = 0
        for para in non_sponsor_subs:
            entry = f"- [{_format_time(para.start_seconds)}] {normalize_quotes(para.text)}"
            if used_chars + len(entry) > budget_chars and used_chars > 0:
                lines.append("…（后续字幕已截断，可调用 `bilibili_transcript` 检索完整原文）")
                break
            lines.append(entry)
            used_chars += len(entry)
    else:
        lines.extend(["", "## 📝 原文字幕摘录", "（无可用字幕或字幕被跳过）"])

    points = bundle.high_energy_points or bundle.pbp_peaks
    if points:
        lines.extend(["", "## 🚀 高能节点"])
        for p in points[:6]:
            kw = "、".join(p.top_keywords) if p.top_keywords else "热度波峰"
            lines.append(f"- [{_format_time(p.time_point)}] 强度 {p.intensity}x：{normalize_quotes(kw)}")

    if bundle.curated_comments:
        lines.extend(["", "## 💬 精选评论（B 档：观众观点）"])
        for comment in bundle.curated_comments[:5]:
            lines.append(f"- {normalize_quotes(comment)}")

    if question:
        lines.extend(["", f"## ❓ 待回答提问", f"- {normalize_quotes(question)}"])

    return "\n".join(lines)


class SubagentRunner:
    """隔离上下文的多模态/纯文本子代理调度器。"""

    def __init__(self, context: Any, cfg: AppConfig):
        self.context = context
        self.cfg = cfg

    def update_config(self, cfg: AppConfig) -> None:
        self.cfg = cfg

    async def _global_provider(self):
        """取 AstrBot 全局默认对话模型（不传 umo，避免被会话配置覆盖）。"""
        getter = getattr(self.context, "get_using_provider_async", None)
        if not callable(getter):
            return None
        try:
            return await getter()
        except Exception as exc:
            logger.warning(f"{LOG} 获取全局默认 Provider 失败: {exc}")
            return None

    async def _session_provider(self, umo: str = ""):
        """取当前会话正在使用的主模型 Provider；失败返回 None。"""
        getter = getattr(self.context, "get_using_provider_async", None)
        if not callable(getter):
            return None
        try:
            return await getter(umo=umo or None)
        except Exception as exc:
            logger.warning(f"{LOG} 获取当前会话 Provider 失败: {exc}")
            return None

    @staticmethod
    def _provider_id(provider: Any) -> str:
        if provider is None:
            return ""
        cfg_dict = getattr(provider, "provider_config", None)
        if isinstance(cfg_dict, dict) and cfg_dict.get("id"):
            return str(cfg_dict["id"])
        meta_fn = getattr(provider, "meta", None)
        if callable(meta_fn):
            try:
                meta = meta_fn()
                if getattr(meta, "id", None):
                    return str(meta.id)
            except Exception:
                pass
        return ""

    @staticmethod
    def _provider_supports_image(provider: Any) -> bool | None:
        """检查 Provider 是否显式声明支持 image 模态（未声明返回 None）。"""
        if provider is None:
            return None
        cfg_dict = getattr(provider, "provider_config", None)
        if not isinstance(cfg_dict, dict):
            return None
        modalities = cfg_dict.get("modalities")
        if not isinstance(modalities, (list, tuple, set)) or not modalities:
            return None
        return "image" in {str(m).strip().lower() for m in modalities}

    def _pick_image_capable_provider(self, exclude_id: str = "") -> Any | None:
        """当默认对话模型明确不含 image 模态时，从已启用的 Chat Provider 中择优挑选视觉模型。"""
        getter = getattr(self.context, "get_all_providers", None)
        if not callable(getter):
            return None
        try:
            providers = getter() or []
        except Exception as exc:
            logger.debug(f"{LOG} 扫描视觉候选 Provider 失败: {exc}")
            return None

        scored: list[tuple[int, Any]] = []
        for prov in providers:
            pid = self._provider_id(prov)
            if not pid or pid == exclude_id:
                continue
            cfg_dict = getattr(prov, "provider_config", None)
            if isinstance(cfg_dict, dict) and cfg_dict.get("enable") is False:
                continue
            if self._provider_supports_image(prov) is not True:
                continue

            low = pid.lower()
            ptype = str((cfg_dict or {}).get("type", "") or "").lower()
            # 跳过已知不支持 /responses 端点的 hy4 误配组合
            if "hy4" in low and ptype == "openai_responses":
                continue

            score = 10
            if "gemini" in low and "flash" in low:
                score += 50
            elif "deepseek-v4.1-flash" in low or "deepseek-v4-flash-vision" in low:
                score += 42
            elif "vision" in low or "-vl" in low or "omni" in low:
                score += 30
            elif "mimo" in low and "flash" in low:
                score += 25
            elif "flash" in low:
                score += 15
            if "hy4" in low:
                score -= 20
            scored.append((score, prov))

        if not scored:
            return None
        scored.sort(key=lambda item: item[0], reverse=True)
        return scored[0][1]

    @staticmethod
    def _compute_attempt_timeout(budget: TimeBudget) -> float:
        """基于 TimeBudget 计算本次调用超时秒数（支持测试用短预算）。"""
        planned = float(budget.subagent_timeout())
        if float(budget.total_seconds) < 20.0:
            avail = budget.remaining() - max(0.0, float(budget.reserve_seconds))
            return max(0.05, min(planned, avail))
        return planned

    async def analyze(
        self,
        bundle: CleanedVideoBundle,
        plan: GatingPlan,
        evidence: EvidenceBundle | None,
        images: Sequence[str],
        *,
        question: str = "",
        umo: str = "",
        budget: TimeBudget | None = None,
    ) -> str:
        """执行子代理提炼：带 TimeBudget 超时保护、阶梯减图重试与原文兜底。"""
        active_budget = budget if budget is not None else TimeBudget()
        system_prompt = pick_system_prompt(plan)
        img_list = [str(p) for p in (images or []) if p]
        full_prompt = build_analysis_input(
            bundle,
            plan,
            question=question or None,
            evidence=evidence,
        )

        provider_id = str(getattr(self.cfg, "vision_provider_id", "") or "").strip()
        provider = None
        if provider_id:
            logger.info(f"{LOG} 视觉子代理：使用指定 Provider {provider_id}")
        else:
            provider = await self._global_provider()
            if provider is None:
                provider = await self._session_provider(umo)
            if provider is None:
                logger.error(f"{LOG} 未配置 vision_provider_id，且无可用全局/会话对话模型")
                return build_fallback_digest(
                    bundle,
                    plan,
                    question=question,
                    reason="当前没有可用的对话模型 Provider",
                )
            provider_id = self._provider_id(provider)
            if img_list and self._provider_supports_image(provider) is False:
                alt_provider = self._pick_image_capable_provider(exclude_id=provider_id)
                if alt_provider is not None:
                    alt_id = self._provider_id(alt_provider)
                    logger.info(
                        f"{LOG} 视觉子代理：默认模型 {provider_id or 'default'} 未声明 image 模态，"
                        f"自动切换视觉模型 {alt_id}"
                    )
                    provider = alt_provider
                    provider_id = alt_id
                else:
                    logger.warning(
                        f"{LOG} 视觉子代理：默认模型 {provider_id or 'default'} 未声明 image 模态且未发现其他视觉模型，继续尝试调用"
                    )
            else:
                logger.info(f"{LOG} 视觉子代理：跟随 AstrBot 默认模型 {provider_id or 'default'}")

        # 构造阶梯尝试列表：全部图 -> fallback_image_indices 精简图 -> 纯文本
        all_indices = list(range(1, len(img_list) + 1))
        attempts: list[tuple[list[int], list[str]]] = []
        if img_list:
            attempts.append((all_indices, list(img_list)))
            if len(img_list) > 4:
                fb_indices = fallback_image_indices(evidence, limit=4)
                if fb_indices and fb_indices != all_indices:
                    subset_imgs = [
                        img_list[i - 1]
                        for i in fb_indices
                        if 0 < i <= len(img_list)
                    ]
                    if subset_imgs:
                        attempts.append((fb_indices, subset_imgs))
        attempts.append(([], []))

        last_error = ""
        for attempt_no, (indices, image_set) in enumerate(attempts):
            if attempt_no > 0:
                min_rem = max(0.05, float(active_budget.reserve_seconds))
                if active_budget.remaining() <= min_rem:
                    last_error = last_error or "时间预算已耗尽"
                    logger.warning(
                        f"{LOG} 剩余时间预算不足（{active_budget.remaining():.1f}s），停止重试并降级原文兜底"
                    )
                    break

            if indices == all_indices:
                prompt_text = full_prompt
            elif indices and evidence is not None:
                prompt_text = build_analysis_input(
                    bundle,
                    plan,
                    question=question or None,
                    evidence=evidence.subset(set(indices)),
                )
            elif not indices:
                prompt_text = build_analysis_input(
                    bundle,
                    plan,
                    question=question or None,
                    evidence=None,
                )
            else:
                prompt_text = full_prompt

            call_kwargs: dict[str, Any] = {
                "prompt": prompt_text,
                "system_prompt": system_prompt,
                "request_max_retries": 1,
            }
            if image_set:
                call_kwargs["image_urls"] = image_set

            timeout_s = self._compute_attempt_timeout(active_budget)

            if provider_id and callable(getattr(self.context, "llm_generate", None)):
                call_t0 = time.monotonic()
                try:
                    resp = await asyncio.wait_for(
                        self.context.llm_generate(chat_provider_id=provider_id, **call_kwargs),
                        timeout=timeout_s,
                    )
                    text = str(getattr(resp, "completion_text", "") or "").strip()
                    if text:
                        logger.info(
                            f"{LOG} 视觉子代理完成 (provider={provider_id}, images={len(image_set)}, "
                            f"attempt={attempt_no + 1}/{len(attempts)}, chars={len(text)}, "
                            f"elapsed={time.monotonic() - call_t0:.1f}s)"
                        )
                        return text
                    last_error = "llm_generate 返回空内容"
                except asyncio.TimeoutError:
                    last_error = f"llm_generate 超时({timeout_s:.1f}s)"
                    logger.warning(
                        f"{LOG} 子代理调用超时(provider={provider_id}, images={len(image_set)}, timeout={timeout_s:.1f}s)"
                    )
                except Exception as exc:
                    last_error = str(exc)
                    logger.warning(
                        f"{LOG} 子代理调用失败(provider={provider_id}, images={len(image_set)}): {exc}"
                    )

            # 若 llm_generate 未成功且仍有预算，尝试 Provider.text_chat 兜底
            if active_budget.remaining() <= max(0.05, float(active_budget.reserve_seconds)) and attempt_no > 0:
                continue

            if provider is None:
                provider = await self._global_provider() or await self._session_provider(umo)
            if provider is not None and callable(getattr(provider, "text_chat", None)):
                timeout_s = self._compute_attempt_timeout(active_budget)
                call_t0 = time.monotonic()
                try:
                    resp = await asyncio.wait_for(
                        provider.text_chat(**call_kwargs),
                        timeout=timeout_s,
                    )
                    text = str(getattr(resp, "completion_text", "") or "").strip()
                    if text:
                        fb_id = self._provider_id(provider) or provider_id or "default"
                        logger.info(
                            f"{LOG} 视觉子代理兜底完成 (provider={fb_id}, images={len(image_set)}, "
                            f"attempt={attempt_no + 1}/{len(attempts)}, chars={len(text)}, "
                            f"elapsed={time.monotonic() - call_t0:.1f}s)"
                        )
                        return text
                    last_error = "text_chat 返回空内容"
                except asyncio.TimeoutError:
                    last_error = f"text_chat 超时({timeout_s:.1f}s)"
                    logger.warning(
                        f"{LOG} 兜底子代理超时(images={len(image_set)}, timeout={timeout_s:.1f}s)"
                    )
                except Exception as exc:
                    last_error = str(exc)
                    logger.warning(
                        f"{LOG} 兜底子代理调用失败(images={len(image_set)}): {exc}"
                    )

        logger.error(f"{LOG} 子代理全部尝试均失败，启用原始结构化兜底: {last_error}")
        return build_fallback_digest(
            bundle,
            plan,
            question=question,
            reason=last_error or "未知异常",
        )


__all__ = [
    "FALLBACK_DIGEST_MARKER",
    "build_fallback_digest",
    "SubagentRunner",
]
