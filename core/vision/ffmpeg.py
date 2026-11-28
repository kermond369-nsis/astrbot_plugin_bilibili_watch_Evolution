"""FFmpeg 音视频提取与单次解码多路采样引擎。

提供：
1. MediaExtractor：ffmpeg 探测、ASR 轻量抽轨、音频本地切片、单帧与区间连拍；
2. build_filter_complex：单次解码双输出（缩略图 + 底栏 HUD）与三输出（缩略图 + 底栏 24% HUD + 顶栏 17% HUD）；
3. sample_stream：带缓存版本校验与三路 -> 两路 -> 仅缩略图优雅降级的单次流解码采样。
"""

from __future__ import annotations

import json
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Sequence

from astrbot.api import logger

from core.models import Sample, SamplingResult
from core.vision.gameplay_hud import HUD_CROP_VERSION, hud_crop_fraction, hud_top_fraction

THUMB_HEIGHT = 480
THUMB_MAX_FRAMES = 300
HUD_MAX_WIDTH = 1920


def plan_thumb_fps(duration: float, max_frames: int = THUMB_MAX_FRAMES) -> float:
    """按片长限制缩略图总数，返回抽样帧率（0.2~2.0 fps）。"""
    duration = max(1.0, float(duration or 0))
    fps = max_frames / duration
    fps = max(0.2, min(2.0, fps))
    return round(fps, 4)


def _is_allowed_url(url: str) -> bool:
    return isinstance(url, str) and url.startswith(("http://", "https://"))


def _crop_expr(fraction: tuple[float, float, float, float]) -> str:
    x, y, w, h = fraction
    return (
        f"crop=trunc(iw*{w}/2)*2:trunc(ih*{h}/2)*2:"
        f"trunc(iw*{x}/2)*2:trunc(ih*{y}/2)*2"
    )


def build_filter_complex(
    thumb_fps: float,
    hud_fps: float,
    portrait: bool = False,
    dual_hud: bool = False,
) -> str:
    """构造单次解码滤镜图。

    - dual_hud=True：三输出 [t]（480P 缩略图）+ [hb]（24% 底栏原生分辨率）+ [ht]（17% 顶栏原生分辨率）；
    - dual_hud=False：双输出 [t] + [hb]。
    """
    bottom_crop = _crop_expr(hud_crop_fraction(portrait))
    if dual_hud:
        top_crop = _crop_expr(hud_top_fraction(portrait))
        return (
            f"[0:v]split=2[vt][vh];"
            f"[vt]fps={thumb_fps},scale=-2:{THUMB_HEIGHT}:flags=bilinear[t];"
            f"[vh]fps={hud_fps},split=2[vhb][vht];"
            f"[vhb]{bottom_crop},scale='min(iw,{HUD_MAX_WIDTH})':-2:flags=lanczos[hb];"
            f"[vht]{top_crop},scale='min(iw,{HUD_MAX_WIDTH})':-2:flags=lanczos[ht]"
        )
    return (
        f"[0:v]split=2[vt][vhb];"
        f"[vt]fps={thumb_fps},scale=-2:{THUMB_HEIGHT}:flags=bilinear[t];"
        f"[vhb]fps={hud_fps},{bottom_crop},scale='min(iw,{HUD_MAX_WIDTH})':-2:flags=lanczos[hb]"
    )


class MediaExtractor:
    """轻量 ffmpeg 封装：音频抽轨、本地切块与按点/区间截帧。"""

    def __init__(self, custom_ffmpeg_path: str = ""):
        self._custom_ffmpeg = (custom_ffmpeg_path or "").strip()
        self._cached_ffmpeg: str | None = None

    def get_ffmpeg_exe(self) -> str:
        """获取可用的 ffmpeg 可执行文件路径（自定义 > PATH > imageio-ffmpeg > 默认名）。"""
        if self._cached_ffmpeg:
            return self._cached_ffmpeg

        if self._custom_ffmpeg and Path(self._custom_ffmpeg).exists():
            self._cached_ffmpeg = self._custom_ffmpeg
            return self._cached_ffmpeg

        sys_path = shutil.which("ffmpeg")
        if sys_path:
            self._cached_ffmpeg = sys_path
            return self._cached_ffmpeg

        try:
            import imageio_ffmpeg

            self._cached_ffmpeg = imageio_ffmpeg.get_ffmpeg_exe()
            return self._cached_ffmpeg
        except Exception:
            pass

        self._cached_ffmpeg = "ffmpeg"
        return self._cached_ffmpeg

    @staticmethod
    def _is_allowed_stream_url(url: str) -> bool:
        """仅接受 http(s) 流地址协议白名单。"""
        return _is_allowed_url(url)

    def extract_asr_audio(
        self,
        audio_stream_url: str,
        output_mp3_path: Path,
        max_duration_seconds: int = 600,
        start_seconds: float = 0.0,
        referer: str = "https://www.bilibili.com/",
        user_agent: str = "",
        cookie: str = "",
        timeout: int = 90,
    ) -> bool:
        """从 Dash 音频流提取 16kHz mono 32kbps mp3 供 ASR 转录。"""
        if not self._is_allowed_stream_url(audio_stream_url):
            logger.warning("拒绝非 http(s) 的音频流地址，跳过抽轨")
            return False
        output_mp3_path = Path(output_mp3_path)
        output_mp3_path.parent.mkdir(parents=True, exist_ok=True)
        headers = f"Referer: {referer}\r\n"
        if user_agent:
            headers += f"User-Agent: {user_agent}\r\n"
        if cookie:
            headers += f"Cookie: {cookie}\r\n"

        cmd = [
            self.get_ffmpeg_exe(),
            "-hide_banner",
            "-loglevel",
            "error",
            "-headers",
            headers,
        ]
        if start_seconds > 0:
            cmd += ["-ss", f"{start_seconds:.2f}"]
        cmd += [
            "-i",
            audio_stream_url,
            "-t",
            str(max_duration_seconds),
            "-vn",
            "-ac",
            "1",
            "-ar",
            "16000",
            "-b:a",
            "32k",
            "-y",
            str(output_mp3_path),
        ]

        try:
            subprocess.run(cmd, check=True, capture_output=True, timeout=timeout)
            return output_mp3_path.exists() and output_mp3_path.stat().st_size > 0
        except Exception as exc:
            logger.error(f"提取 ASR 音频流失败: {exc}")
            return False

    def slice_audio(
        self,
        source_path: Path,
        output_path: Path,
        start_seconds: float,
        duration_seconds: int,
    ) -> bool:
        """把本地已下载的整段音频无损切块，避免重复连 CDN。"""
        source_path = Path(source_path)
        output_path = Path(output_path)
        if not source_path.exists() or duration_seconds <= 0:
            return False
        output_path.parent.mkdir(parents=True, exist_ok=True)
        cmd = [
            self.get_ffmpeg_exe(),
            "-hide_banner",
            "-loglevel",
            "error",
            "-ss",
            f"{max(0.0, start_seconds):.2f}",
            "-t",
            str(int(duration_seconds)),
            "-i",
            str(source_path),
            "-vn",
            "-c",
            "copy",
            "-y",
            str(output_path),
        ]
        try:
            subprocess.run(cmd, check=True, capture_output=True, timeout=60)
            return output_path.exists() and output_path.stat().st_size > 0
        except Exception as exc:
            logger.warning(f"本地切分 ASR 音频失败: {exc}")
            return False

    def extract_frames(
        self,
        video_stream_url: str,
        timestamps: Sequence[float],
        out_dir: Path,
        height: int = 480,
        referer: str = "https://www.bilibili.com/",
        user_agent: str = "",
        cookie: str = "",
    ) -> list[tuple[Path, float]]:
        """截取多个指定秒数的单帧画面；height<=0 表示保留原生分辨率。"""
        if not self._is_allowed_stream_url(video_stream_url):
            logger.warning("拒绝非 http(s) 的视频流地址，跳过截帧")
            return []
        out_dir = Path(out_dir)
        out_dir.mkdir(parents=True, exist_ok=True)
        headers = f"Referer: {referer}\r\n"
        if user_agent:
            headers += f"User-Agent: {user_agent}\r\n"
        if cookie:
            headers += f"Cookie: {cookie}\r\n"

        extracted: list[tuple[Path, float]] = []
        for index, seconds in enumerate(timestamps, start=1):
            out_file = out_dir / f"frame_{index:02d}_{int(seconds)}s.jpg"
            cmd = [
                self.get_ffmpeg_exe(),
                "-hide_banner",
                "-loglevel",
                "error",
                "-headers",
                headers,
                "-ss",
                f"{seconds:.1f}",
                "-i",
                video_stream_url,
                "-frames:v",
                "1",
            ]
            if height and height > 0:
                cmd += ["-vf", f"scale=-2:{height}"]
            cmd += ["-q:v", "3", "-y", str(out_file)]
            try:
                subprocess.run(cmd, check=True, capture_output=True, timeout=30)
                if out_file.exists() and out_file.stat().st_size > 0:
                    extracted.append((out_file, seconds))
            except Exception as exc:
                logger.warning(f"截帧失败 timestamp={seconds}: {exc}")
                continue
        return extracted

    def extract_frame_range(
        self,
        video_stream_url: str,
        start_seconds: float,
        end_seconds: float,
        count: int = 4,
        out_dir: Path | None = None,
        height: int = 720,
        referer: str = "https://www.bilibili.com/",
        user_agent: str = "",
        cookie: str = "",
    ) -> list[tuple[Path, float]]:
        """在时间区间 [start_seconds, end_seconds] 内均匀截取 1~6 帧连续画面。"""
        if not self._is_allowed_stream_url(video_stream_url):
            logger.warning("拒绝非 http(s) 的视频流地址，跳过区间截帧")
            return []

        n = max(1, min(6, int(4 if count is None else count)))
        start = max(0.0, float(start_seconds))
        end = max(0.0, float(end_seconds))
        if end < start:
            start, end = end, start

        if abs(end - start) < 1e-6:
            timestamps = [round(start, 2)]
        elif n == 1:
            timestamps = [round((start + end) / 2.0, 2)]
        else:
            step = (end - start) / (n - 1)
            raw_ts = [round(start + step * i, 2) for i in range(n)]
            timestamps = []
            for ts in raw_ts:
                if not timestamps or ts != timestamps[-1]:
                    timestamps.append(ts)

        target_dir = (
            Path(out_dir)
            if out_dir is not None
            else Path(tempfile.gettempdir()) / "bili_watch_range_frames"
        )
        return self.extract_frames(
            video_stream_url,
            timestamps,
            target_dir,
            height=height,
            referer=referer,
            user_agent=user_agent,
            cookie=cookie,
        )


def _run(cmd: list[str], timeout: int) -> tuple[int, str]:
    try:
        proc = subprocess.run(cmd, check=False, capture_output=True, timeout=timeout)
        tail = (proc.stderr or b"").decode("utf-8", "replace").strip()
        if len(tail) > 800:
            tail = tail[-800:]
        return proc.returncode, tail
    except subprocess.TimeoutExpired:
        return -9, "ffmpeg 超时"
    except Exception as exc:  # pragma: no cover
        return -1, str(exc)


def _clear_jpgs(directory: Path) -> None:
    if directory.exists():
        for old in directory.glob("*.jpg"):
            old.unlink(missing_ok=True)


def _load_cache(
    meta_path: Path,
    duration: float,
    thumb_fps: float,
    hud_interval: float,
    thumb_dir: Path,
    hud_dir: Path,
    hud_top_dir: Path,
    *,
    dual_hud: bool = False,
    source_width: int = 0,
    source_height: int = 0,
    portrait: bool = False,
) -> SamplingResult | None:
    try:
        data = json.loads(meta_path.read_text(encoding="utf-8"))
    except Exception:
        return None

    want_hud = hud_interval > 0
    want_dual = bool(dual_hud and want_hud)

    if abs(float(data.get("duration", -1)) - duration) > 1.0:
        return None
    if abs(float(data.get("thumb_fps", 0)) - thumb_fps) > 0.01:
        return None
    if abs(float(data.get("hud_interval", 0)) - hud_interval) > 0.01:
        return None
    if int(data.get("crop_version", 0)) != HUD_CROP_VERSION:
        return None
    if bool(data.get("dual_hud", False)) != want_dual:
        return None
    if int(data.get("source_width", 0)) != int(source_width):
        return None
    if int(data.get("source_height", 0)) != int(source_height):
        return None
    if bool(data.get("portrait", False)) != bool(portrait):
        return None

    thumbs = sorted(thumb_dir.glob("*.jpg")) if thumb_dir.exists() else []
    huds = sorted(hud_dir.glob("*.jpg")) if hud_dir.exists() else []
    hud_tops = sorted(hud_top_dir.glob("*.jpg")) if hud_top_dir.exists() else []

    if not thumbs or len(thumbs) < max(1, int(data.get("thumb_count", 0)) - 2):
        return None
    if want_hud and (not huds or len(huds) < max(1, int(data.get("hud_count", 0)) - 2)):
        return None
    if want_dual and (not hud_tops or len(hud_tops) < max(1, int(data.get("hud_top_count", 0)) - 2)):
        return None

    thumb_samples = [
        Sample(index=i + 1, time=round(i / thumb_fps, 2), thumb=path)
        for i, path in enumerate(thumbs)
    ]
    hud_samples: list[Sample] = []
    if want_hud and huds:
        hud_fps = round(1.0 / hud_interval, 4)
        for i, path in enumerate(huds):
            top_path = hud_tops[i] if (want_dual and i < len(hud_tops)) else None
            hud_samples.append(
                Sample(
                    index=i + 1,
                    time=round(i / hud_fps, 2),
                    hud=path,
                    hud_top=top_path,
                )
            )

    return SamplingResult(
        thumbs=thumb_samples,
        huds=hud_samples,
        thumb_fps=thumb_fps,
        hud_interval=hud_interval,
        duration=duration,
        source="cache",
    )


def sample_stream(
    video_url: str,
    duration: float,
    out_dir: Path,
    ffmpeg_exe: str = "ffmpeg",
    referer: str = "https://www.bilibili.com/",
    user_agent: str = "",
    cookie: str = "",
    thumb_fps: float | None = None,
    hud_interval: float = 0.0,
    portrait: bool = False,
    dual_hud: bool = False,
    source_width: int = 0,
    source_height: int = 0,
    force: bool = False,
) -> SamplingResult:
    """单次解码采样，支持缓存复用与三输出 -> 双输出 -> 仅缩略图优雅降级。

    - hud_interval <= 0：仅采样缩略图；
    - hud_interval > 0 且 dual_hud=False：产出 thumbs/ + hud/；
    - hud_interval > 0 且 dual_hud=True：单次解码同时产出 thumbs/ + hud/（底栏 24%）+ hud_top/（顶栏 17%）。
    """
    if not _is_allowed_url(video_url):
        return SamplingResult(duration=duration, error="非 http(s) 流地址", source="ffmpeg")

    duration = max(0.0, float(duration or 0))
    thumb_fps = float(thumb_fps or plan_thumb_fps(duration))
    hud_interval = max(0.0, float(hud_interval or 0.0))
    want_dual = bool(dual_hud and hud_interval > 0)

    out_dir = Path(out_dir)
    thumb_dir = out_dir / "thumbs"
    hud_dir = out_dir / "hud"
    hud_top_dir = out_dir / "hud_top"
    meta_path = out_dir / "sample_meta.json"

    if not force and meta_path.exists():
        cached = _load_cache(
            meta_path,
            duration,
            thumb_fps,
            hud_interval,
            thumb_dir,
            hud_dir,
            hud_top_dir,
            dual_hud=want_dual,
            source_width=source_width,
            source_height=source_height,
            portrait=portrait,
        )
        if cached is not None:
            return cached

    thumb_dir.mkdir(parents=True, exist_ok=True)
    _clear_jpgs(thumb_dir)
    _clear_jpgs(hud_dir)
    _clear_jpgs(hud_top_dir)

    headers = f"Referer: {referer}\r\n"
    if user_agent:
        headers += f"User-Agent: {user_agent}\r\n"
    if cookie:
        headers += f"Cookie: {cookie}\r\n"

    hud_fps = round(1.0 / hud_interval, 4) if hud_interval > 0 else 0.0
    effective_dual = bool(want_dual and hud_fps > 0)
    base = [
        ffmpeg_exe,
        "-hide_banner",
        "-loglevel",
        "error",
        "-nostdin",
        "-headers",
        headers,
        "-i",
        video_url,
        "-an",
    ]

    ran_ok = False
    if effective_dual:
        hud_dir.mkdir(parents=True, exist_ok=True)
        hud_top_dir.mkdir(parents=True, exist_ok=True)
        cmd = base + [
            "-filter_complex",
            build_filter_complex(thumb_fps, hud_fps, portrait=portrait, dual_hud=True),
            "-map", "[t]", "-q:v", "4", str(thumb_dir / "%05d.jpg"),
            "-map", "[hb]", "-q:v", "3", str(hud_dir / "%05d.jpg"),
            "-map", "[ht]", "-q:v", "3", str(hud_top_dir / "%05d.jpg"),
            "-y",
        ]
        timeout = int(max(200, duration * 2.4))
        code, err = _run(cmd, timeout)
        if code == 0:
            ran_ok = True
        else:
            logger.warning(f"双区 HUD 三输出采样失败({code})，回退为底栏双输出: {err}")
            _clear_jpgs(thumb_dir)
            _clear_jpgs(hud_dir)
            _clear_jpgs(hud_top_dir)
            effective_dual = False

    if not ran_ok and hud_fps > 0:
        hud_dir.mkdir(parents=True, exist_ok=True)
        cmd = base + [
            "-filter_complex",
            build_filter_complex(thumb_fps, hud_fps, portrait=portrait, dual_hud=False),
            "-map", "[t]", "-q:v", "4", str(thumb_dir / "%05d.jpg"),
            "-map", "[hb]", "-q:v", "3", str(hud_dir / "%05d.jpg"),
            "-y",
        ]
        timeout = int(max(180, duration * 2.2))
        code, err = _run(cmd, timeout)
        if code == 0:
            ran_ok = True
        else:
            logger.warning(f"HUD 双输出采样失败({code})，回退为仅缩略图: {err}")
            _clear_jpgs(thumb_dir)
            _clear_jpgs(hud_dir)
            hud_fps = 0.0

    if not ran_ok:
        cmd = base + [
            "-vf", f"fps={thumb_fps},scale=-2:{THUMB_HEIGHT}:flags=bilinear",
            "-q:v", "4", str(thumb_dir / "%05d.jpg"),
            "-y",
        ]
        timeout = int(max(120, duration * 2.0))
        code, err = _run(cmd, timeout)
        if code != 0:
            return SamplingResult(duration=duration, thumb_fps=thumb_fps, error=err, source="ffmpeg")

    thumbs = sorted(thumb_dir.glob("*.jpg"))
    huds = sorted(hud_dir.glob("*.jpg")) if hud_dir.exists() else []
    hud_tops = sorted(hud_top_dir.glob("*.jpg")) if (effective_dual and hud_top_dir.exists()) else []
    if not thumbs:
        return SamplingResult(duration=duration, thumb_fps=thumb_fps, error="未产出缩略图", source="ffmpeg")

    thumb_samples = [
        Sample(index=i + 1, time=round(i / thumb_fps, 2), thumb=path)
        for i, path in enumerate(thumbs)
    ]
    hud_samples: list[Sample] = []
    if huds and hud_fps > 0:
        for i, path in enumerate(huds):
            top_path = hud_tops[i] if (effective_dual and i < len(hud_tops)) else None
            hud_samples.append(
                Sample(
                    index=i + 1,
                    time=round(i / hud_fps, 2),
                    hud=path,
                    hud_top=top_path,
                )
            )

    actual_dual = bool(effective_dual and hud_tops)
    result = SamplingResult(
        thumbs=thumb_samples,
        huds=hud_samples,
        thumb_fps=thumb_fps,
        hud_interval=round(1.0 / hud_fps, 2) if hud_fps > 0 else 0.0,
        duration=duration,
        source="ffmpeg",
    )

    try:
        meta_path.write_text(
            json.dumps(
                {
                    "duration": duration,
                    "thumb_fps": thumb_fps,
                    "hud_interval": result.hud_interval,
                    "thumb_count": len(thumb_samples),
                    "hud_count": len(hud_samples),
                    "hud_top_count": len(hud_tops) if actual_dual else 0,
                    "dual_hud": actual_dual,
                    "source_width": int(source_width),
                    "source_height": int(source_height),
                    "portrait": bool(portrait),
                    "crop_version": HUD_CROP_VERSION,
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
    except Exception:
        pass
    return result


__all__ = [
    "THUMB_HEIGHT",
    "THUMB_MAX_FRAMES",
    "HUD_MAX_WIDTH",
    "MediaExtractor",
    "plan_thumb_fps",
    "build_filter_complex",
    "sample_stream",
]
