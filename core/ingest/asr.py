"""ASR 语音识别引擎与转录文本特化清洗（Ingest ASR）。

统一承载：
1. `ASRResult` 与 `BaseASREngine` 抽象协议；
2. `MimoASREngine`（小米 MiMo-V2.5-ASR，纯标准库 urllib）；
3. `OpenAICompatibleASREngine`（支持 `response_format=verbose_json` 真实分段时间戳 + HTTP 400/422 自动回退）；
4. `clean_asr_transcript`（幻觉过滤、复读抑制、按领域隔离的 BA 术语纠偏、自定义术语表）；
5. `convert_asr_text_to_subtitles` 与 `convert_asr_segments_to_subtitles`。
"""

from __future__ import annotations

import base64
import json
import re
import urllib.error
import urllib.request
import uuid
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Sequence

from astrbot.api import logger
from core.models import RawSubtitleItem

# =====================================================================
# 1. ASR 协议与引擎实现
# =====================================================================


@dataclass
class ASRResult:
    """单次 ASR 转录返回结果（含可选真实分段时间戳）。"""

    text: str
    duration_seconds: float = 0.0
    language: str = "auto"
    raw_response: dict | None = None
    segments: list[tuple[float, float, str]] = field(default_factory=list)


class BaseASREngine(ABC):
    """ASR 引擎抽象基类。"""

    @abstractmethod
    def transcribe(
        self,
        audio_bytes: bytes,
        audio_format: str = "mp3",
        language: str = "auto",
        timeout: int = 30,
    ) -> ASRResult:
        """执行语音识别转录。"""


class MimoASREngine(BaseASREngine):
    """小米 MiMo 语音识别引擎（Chat Completions 音频协议，零第三方依赖）。"""

    def __init__(
        self,
        api_key: str,
        base_url: str = "https://api.xiaomimimo.com/v1",
        model: str = "mimo-v2.5-asr",
    ):
        self.api_key = api_key.strip()
        self.base_url = base_url.rstrip("/")
        self.model = model

    def transcribe(
        self,
        audio_bytes: bytes,
        audio_format: str = "mp3",
        language: str = "auto",
        timeout: int = 30,
    ) -> ASRResult:
        if not self.api_key:
            raise ValueError("小米 MiMo API Key 未配置")

        fmt = audio_format.lower().strip(".")
        if fmt not in ("mp3", "wav"):
            fmt = "mp3"

        mime_type = "audio/wav" if fmt == "wav" else "audio/mp3"
        encoded_audio = base64.b64encode(audio_bytes).decode("ascii")
        data_url = f"data:{mime_type};base64,{encoded_audio}"

        payload = {
            "model": self.model,
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "input_audio",
                            "input_audio": {"data": data_url},
                        }
                    ],
                }
            ],
            "asr_options": {
                "language": language if language in ("zh", "en") else "auto",
            },
        }

        url = f"{self.base_url}/chat/completions"
        req_data = json.dumps(payload).encode("utf-8")
        headers = {
            "Content-Type": "application/json",
            "api-key": self.api_key,
            "Authorization": f"Bearer {self.api_key}",
        }
        req = urllib.request.Request(url, data=req_data, headers=headers, method="POST")

        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                resp_bytes = resp.read()
                data = json.loads(resp_bytes.decode("utf-8"))
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", "replace")
            logger.error(f"MiMo ASR HTTP 失败 code={exc.code}: {body}")
            raise RuntimeError(f"MiMo ASR 接口错误 code={exc.code}: {body}") from exc
        except Exception as exc:
            logger.error(f"MiMo ASR 网络请求异常: {exc}")
            raise RuntimeError(f"MiMo ASR 请求异常: {exc}") from exc

        choices = data.get("choices") or []
        if not choices:
            return ASRResult(text="", raw_response=data)

        content = choices[0].get("message", {}).get("content", "") or ""
        usage = data.get("usage") or {}
        duration = float(usage.get("seconds") or 0.0)

        return ASRResult(
            text=content.strip(),
            duration_seconds=duration,
            language=language,
            raw_response=data,
        )


class OpenAICompatibleASREngine(BaseASREngine):
    """OpenAI 兼容规范 ASR 引擎（SiliconFlow / Groq / Whisper / Faster-Whisper）。"""

    def __init__(
        self,
        api_key: str,
        base_url: str = "https://api.siliconflow.cn/v1",
        model: str = "FunAudioLLM/SenseVoiceSmall",
    ):
        self.api_key = api_key.strip()
        self.base_url = base_url.rstrip("/")
        self.model = model

    def _build_multipart(
        self,
        audio_bytes: bytes,
        filename: str,
        content_type: str,
        language: str,
        response_format: str | None = "verbose_json",
    ) -> tuple[bytes, str]:
        boundary = f"----WebKitFormBoundary{uuid.uuid4().hex}"
        body_parts: list[bytes] = []

        body_parts.append(
            f'--{boundary}\r\nContent-Disposition: form-data; name="model"\r\n\r\n{self.model}\r\n'.encode()
        )

        if language and language != "auto":
            body_parts.append(
                f'--{boundary}\r\nContent-Disposition: form-data; name="language"\r\n\r\n{language}\r\n'.encode()
            )

        if response_format:
            body_parts.append(
                f'--{boundary}\r\nContent-Disposition: form-data; name="response_format"\r\n\r\n{response_format}\r\n'.encode()
            )

        file_header = (
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="file"; filename="{filename}"\r\n'
            f"Content-Type: {content_type}\r\n\r\n"
        ).encode()
        body_parts.append(file_header)
        body_parts.append(audio_bytes)
        body_parts.append(b"\r\n")
        body_parts.append(f"--{boundary}--\r\n".encode())
        return b"".join(body_parts), boundary

    def _post_transcription(
        self,
        url: str,
        full_body: bytes,
        boundary: str,
        timeout: int,
    ) -> dict:
        headers = {
            "Content-Type": f"multipart/form-data; boundary={boundary}",
            "Authorization": f"Bearer {self.api_key}",
        }
        req = urllib.request.Request(url, data=full_body, headers=headers, method="POST")
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            resp_bytes = resp.read()
            return json.loads(resp_bytes.decode("utf-8"))

    def transcribe(
        self,
        audio_bytes: bytes,
        audio_format: str = "mp3",
        language: str = "auto",
        timeout: int = 30,
    ) -> ASRResult:
        if not self.api_key:
            raise ValueError("ASR API Key 未配置")

        fmt = audio_format.lower().strip(".")
        filename = f"audio.{fmt}"
        content_type = "audio/mpeg" if fmt == "mp3" else f"audio/{fmt}"
        url = f"{self.base_url}/audio/transcriptions"

        full_body, boundary = self._build_multipart(
            audio_bytes, filename, content_type, language, response_format="verbose_json"
        )

        try:
            data = self._post_transcription(url, full_body, boundary, timeout)
        except urllib.error.HTTPError as exc:
            err_text = exc.read().decode("utf-8", "replace")
            if exc.code in (400, 422):
                logger.warning(
                    f"OpenAI ASR 不支持 response_format=verbose_json (HTTP {exc.code})，去掉该字段重试一次"
                )
                fallback_body, fallback_boundary = self._build_multipart(
                    audio_bytes, filename, content_type, language, response_format=None
                )
                try:
                    data = self._post_transcription(url, fallback_body, fallback_boundary, timeout)
                except urllib.error.HTTPError as retry_exc:
                    retry_err = retry_exc.read().decode("utf-8", "replace")
                    logger.error(f"OpenAI ASR HTTP 重试失败 code={retry_exc.code}: {retry_err}")
                    raise RuntimeError(
                        f"OpenAI ASR 失败 code={retry_exc.code}: {retry_err}"
                    ) from retry_exc
                except Exception as retry_exc:
                    logger.error(f"OpenAI ASR 重试网络异常: {retry_exc}")
                    raise RuntimeError(f"OpenAI ASR 请求异常: {retry_exc}") from retry_exc
            else:
                logger.error(f"OpenAI ASR HTTP 失败 code={exc.code}: {err_text}")
                raise RuntimeError(f"OpenAI ASR 失败 code={exc.code}: {err_text}") from exc
        except Exception as exc:
            logger.error(f"OpenAI ASR 网络异常: {exc}")
            raise RuntimeError(f"OpenAI ASR 请求异常: {exc}") from exc

        segments: list[tuple[float, float, str]] = []
        for seg in data.get("segments") or []:
            if not isinstance(seg, dict):
                continue
            seg_text = str(seg.get("text") or "").strip()
            if not seg_text:
                continue
            try:
                start = float(seg.get("start") if seg.get("start") is not None else 0.0)
                end = float(seg.get("end") if seg.get("end") is not None else start)
            except (TypeError, ValueError):
                continue
            if end < start:
                end = start
            segments.append((start, end, seg_text))

        text = str(data.get("text") or "").strip()
        if not text and segments:
            text = " ".join(s[2] for s in segments).strip()
        duration = float(data.get("duration") or 0.0)
        detected_lang = str(data.get("language") or language)

        return ASRResult(
            text=text,
            duration_seconds=duration,
            language=detected_lang,
            raw_response=data,
            segments=segments,
        )


# =====================================================================
# 2. ASR 文本清洗与字幕转换
# =====================================================================

ASR_HALLUCINATIONS: tuple[str, ...] = (
    "请不吝点赞", "订阅我的频道", "谢谢观看", "优酷独家播出", "爱奇艺独家",
    "字幕由", "未经著作权人", "请点赞投币", "欢迎在评论区留言", "敬请关注",
    "thank you for watching", "subtitles by", "please subscribe",
)

# 蔚蓝档案领域触发词（避免非 BA 视频被误替换“大招充能”等专有词）
BA_DOMAIN_CUES: tuple[str, ...] = (
    "蔚蓝档案", "碧蓝档案", "blue archive", "ブルアカ",
    "总力战", "大决战", "制约解除", "赛特", "沙勒",
    "sensei", "阿罗娜", "爱丽丝", "格里高利", "格里戈利",
)

# 未传 domain_hints 时，仅在文本自身出现明确 BA 语境词时才启用 BA 术语表
_BA_TEXT_SELF_CUES: tuple[str, ...] = BA_DOMAIN_CUES + (
    "总力赞", "爱利丝", "阿罗那", "白子", "先森",
)

BA_GLOSSARY_REPLACEMENTS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"神色[，,。\s]*先森", re.IGNORECASE), "Sensei"),
    (re.compile(r"(?:邻占|临占|遴战|邻战)", re.IGNORECASE), "临战"),
    (re.compile(r"总力赞", re.IGNORECASE), "总力战"),
    (re.compile(r"大招充能", re.IGNORECASE), "EX技能充能"),
    (re.compile(r"爱利丝", re.IGNORECASE), "爱丽丝"),
    (re.compile(r"阿罗那", re.IGNORECASE), "阿罗娜"),
    (re.compile(r"白子[·\s]*带扣", re.IGNORECASE), "白子（骑行）"),
]

# 向后兼容别名
ANIME_GLOSSARY_REPLACEMENTS = BA_GLOSSARY_REPLACEMENTS


def _should_apply_ba_glossary(domain_hints: str, text: str = "") -> bool:
    """严格按领域隔离 BA 术语纠偏：

    - 传入了非空 `domain_hints` 时，仅当命中 `BA_DOMAIN_CUES` 才启用；
    - `domain_hints` 为空时，仅当文本自身明确包含 BA 特征词才启用，
      避免非 BA 视频（如原神/科技视频）在未传 hints 时被误改写“大招充能”。
    """
    hints = (domain_hints or "").strip().lower()
    if hints:
        return any(cue in hints for cue in BA_DOMAIN_CUES)
    lowered_text = (text or "").lower()
    return any(cue in lowered_text for cue in _BA_TEXT_SELF_CUES)


def clean_asr_transcript(
    text: str,
    domain_hints: str = "",
    custom_glossary: dict[str, str] | None = None,
) -> str:
    """清洗 ASR 原始文本：幻觉过滤、复读抑制、领域隔离术语纠偏与自定义术语表。"""
    if not text:
        return ""

    cleaned = text.strip()

    # 1. 过滤幻觉词
    for hal in ASR_HALLUCINATIONS:
        cleaned = re.sub(re.escape(hal), "", cleaned, flags=re.IGNORECASE)

    # 2. 抑制重复字符/词语死循环 (如 "啊啊啊啊啊啊..." 或 "对对对对对对...")
    cleaned = re.sub(r"(.)\1{5,}", r"\1\1", cleaned)
    cleaned = re.sub(r"(.{2,4})\1{4,}", r"\1\1", cleaned)

    # 3. 领域术语纠偏（严格领域隔离）
    if _should_apply_ba_glossary(domain_hints, cleaned):
        for pattern, replacement in BA_GLOSSARY_REPLACEMENTS:
            cleaned = pattern.sub(replacement, cleaned)

    # 4. 自定义术语替换表
    if custom_glossary:
        for src, dst in custom_glossary.items():
            if src:
                cleaned = cleaned.replace(str(src), str(dst))

    return cleaned.strip()


def convert_asr_text_to_subtitles(
    asr_text: str,
    total_duration: float,
    domain_hints: str = "",
    custom_glossary: dict[str, str] | None = None,
) -> list[RawSubtitleItem]:
    """将整段 ASR 文本按标点自然断句，并按字数比例分配近似时间戳。"""
    clean_text = clean_asr_transcript(
        asr_text, domain_hints=domain_hints, custom_glossary=custom_glossary
    )
    if not clean_text:
        return []

    dur = max(0.0, float(total_duration or 0.0))
    sentences = [s.strip() for s in re.split(r"([。！？!？；;\n]+)", clean_text) if s.strip()]
    merged_sentences: list[str] = []
    i = 0
    while i < len(sentences):
        sentence = sentences[i]
        if i + 1 < len(sentences) and re.match(r"^[。！？!？；;\n]+$", sentences[i + 1]):
            sentence += sentences[i + 1]
            i += 2
        else:
            i += 1
        if len(sentence) >= 2:
            merged_sentences.append(sentence)

    if not merged_sentences:
        return [RawSubtitleItem(start=0.0, end=dur, content=clean_text)]

    total_chars = sum(len(s) for s in merged_sentences)
    items: list[RawSubtitleItem] = []
    current_time = 0.0

    for s in merged_sentences:
        fraction = len(s) / max(1, total_chars)
        seg_duration = max(1.0, fraction * dur) if dur > 0 else 0.0
        end_time = min(dur, current_time + seg_duration)
        items.append(
            RawSubtitleItem(
                start=round(current_time, 2),
                end=round(end_time, 2),
                content=s,
            )
        )
        current_time = end_time

    return items


def convert_asr_segments_to_subtitles(
    segments: Sequence[tuple[float, float, str]],
    offset: float = 0.0,
    domain_hints: str = "",
    custom_glossary: dict[str, str] | None = None,
) -> list[RawSubtitleItem]:
    """将带真实起止时间戳的 ASR segments 清洗并转换为 RawSubtitleItem。"""
    if not segments:
        return []

    base_offset = float(offset or 0.0)
    items: list[RawSubtitleItem] = []

    for seg in segments:
        if not isinstance(seg, (tuple, list)) or len(seg) < 3:
            continue
        raw_start, raw_end, raw_text = seg[0], seg[1], seg[2]
        cleaned = clean_asr_transcript(
            str(raw_text or ""),
            domain_hints=domain_hints,
            custom_glossary=custom_glossary,
        )
        if not cleaned:
            continue
        try:
            start = round(max(0.0, float(raw_start) + base_offset), 2)
            end = round(max(start, float(raw_end) + base_offset), 2)
        except (TypeError, ValueError):
            continue
        items.append(RawSubtitleItem(start=start, end=end, content=cleaned))

    items.sort(key=lambda item: (item.start, item.end))
    return items


__all__ = [
    "ASRResult",
    "BaseASREngine",
    "MimoASREngine",
    "OpenAICompatibleASREngine",
    "ASR_HALLUCINATIONS",
    "BA_DOMAIN_CUES",
    "BA_GLOSSARY_REPLACEMENTS",
    "ANIME_GLOSSARY_REPLACEMENTS",
    "clean_asr_transcript",
    "convert_asr_text_to_subtitles",
    "convert_asr_segments_to_subtitles",
]
