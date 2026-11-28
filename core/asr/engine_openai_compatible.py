"""OpenAI 兼容规范的 ASR 引擎（兼容 SiliconFlow / Groq / Faster-Whisper / 官方 Whisper）。

标准接口：POST {base_url}/audio/transcriptions (multipart/form-data)
纯标准库 urllib 实现 multipart 上传，零第三方依赖。
支持多语言识别（中文、英语、日语、韩语等），完美补充二次元多语言切片场景。
"""

from __future__ import annotations

import json
import urllib.error
import urllib.request
import uuid

from astrbot.api import logger
from core.asr.base import ASRResult, BaseASREngine


class OpenAICompatibleASREngine(BaseASREngine):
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

        # 字段: model
        body_parts.append(
            f'--{boundary}\r\nContent-Disposition: form-data; name="model"\r\n\r\n{self.model}\r\n'.encode()
        )

        # 字段: language (可选)
        if language and language != "auto":
            body_parts.append(
                f'--{boundary}\r\nContent-Disposition: form-data; name="language"\r\n\r\n{language}\r\n'.encode()
            )

        # 字段: response_format (可选，用于获取真实分段时间戳)
        if response_format:
            body_parts.append(
                f'--{boundary}\r\nContent-Disposition: form-data; name="response_format"\r\n\r\n{response_format}\r\n'.encode()
            )

        # 字段: file
        file_header = (
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="file"; filename="{filename}"\r\n'
            f"Content-Type: {content_type}\r\n\r\n"
        ).encode()
        body_parts.append(file_header)
        body_parts.append(audio_bytes)
        body_parts.append(b"\r\n")

        # 结束边界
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
