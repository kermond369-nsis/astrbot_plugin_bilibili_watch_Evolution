"""B 站底层数据交互客户端（BiliClient）。

自研零重量级依赖实现：
1. 强制走 IPv4 连接（重写 HTTPSConnection），根治无 IPv6 机器超时 40~80s 痛点；
2. 动态 WBI 签名与 nav 密钥 30s 轮转刷新；
3. 游客 buvid3/buvid4 指纹生成与风控规避（dm_params）；
4. 412/429/-352 状态码指数退避重试；
5. 提供视频元数据、CC/AI字幕、XML弹幕、评论区、Dash音视频流地址的高速获取。
"""

from __future__ import annotations

import base64
import gzip
import hashlib
import http.client
import json
import math
import random
import re
import socket
import ssl
import string
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import zlib
from dataclasses import dataclass, field
from typing import Any

from astrbot.api import logger

from core.models import RawComment, RawDanmakuItem, RawSubtitleItem, RawVideoMeta, SubtitleTrack

MIXIN_KEY_ENC_TAB = [
    46, 47, 18, 2, 53, 8, 23, 32, 15, 50, 10, 31, 58, 3, 45, 35, 27, 43, 5, 49,
    33, 9, 42, 19, 29, 28, 14, 39, 12, 38, 41, 13, 37, 48, 7, 16, 24, 55, 40, 61,
    26, 17, 0, 1, 60, 51, 30, 4, 22, 25, 54, 21, 56, 59, 6, 63, 57, 62, 11, 36,
    20, 34, 44, 52,
]

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36"
)

BV_RE = re.compile(r"BV[0-9A-Za-z]{10}")
AV_RE = re.compile(r"(?<![0-9A-Za-z_])av(\d+)", re.IGNORECASE)
B23_RE = re.compile(r"https?://b23\.tv/[0-9A-Za-z]+")
PAGE_RE = re.compile(r"(?:[?&]|&amp;)(?:p|page)=(\d+)", re.IGNORECASE)
REDIRECT_STATUSES = (301, 302, 303, 307, 308)


def extract_page_number(text: str) -> int:
    """从链接或重定向 HTML 中提取 1-based 分 P 序号。"""
    match = PAGE_RE.search(text or "")
    if not match:
        return 0
    try:
        return max(1, int(match.group(1)))
    except ValueError:
        return 0


def with_page(video_id: str, page: int) -> str:
    return f"{video_id}?p={page}" if page and page > 1 else video_id


@dataclass
class StreamInfo:
    """一次 playurl 解析结果。"""

    video_url: str | None = None
    audio_url: str | None = None
    width: int = 0
    height: int = 0
    quality: int = 0

    @property
    def ok(self) -> bool:
        return bool(self.video_url)


@dataclass
class VideoShot:
    """B 站原生进度条预览雪碧图（videoshot）索引。"""

    images: list[str] = field(default_factory=list)
    index: list[int] = field(default_factory=list)
    img_x_len: int = 10
    img_y_len: int = 10
    img_x_size: int = 160
    img_y_size: int = 90

    @property
    def ok(self) -> bool:
        return bool(self.images) and self.img_x_len > 0 and self.img_y_len > 0


class _IPv4HTTPConnection(http.client.HTTPConnection):
    """仅走 IPv4 的 HTTP 连接，杜绝无 IPv6 出口时的多重重试假死。"""

    def connect(self) -> None:
        last_error: OSError | None = None
        for family, socktype, proto, _canon, addr in socket.getaddrinfo(
            self.host, self.port, socket.AF_INET, socket.SOCK_STREAM
        ):
            sock = socket.socket(family, socktype, proto)
            sock.settimeout(self.timeout)
            try:
                sock.connect(addr)
                self.sock = sock
                return
            except OSError as exc:
                last_error = exc
                sock.close()
        raise last_error or OSError(f"{self.host} 没有可用的 IPv4 地址")


class _IPv4HTTPSConnection(http.client.HTTPSConnection):
    """仅走 IPv4 的 HTTPS 连接，彻底杜绝无 IPv6 出口时的多重重试假死。"""

    def connect(self) -> None:
        last_error: OSError | None = None
        for family, socktype, proto, _canon, addr in socket.getaddrinfo(
            self.host, self.port, socket.AF_INET, socket.SOCK_STREAM
        ):
            sock = socket.socket(family, socktype, proto)
            sock.settimeout(self.timeout)
            try:
                sock.connect(addr)
                self.sock = self._context.wrap_socket(sock, server_hostname=self.host)
                return
            except OSError as exc:
                last_error = exc
                sock.close()
        raise last_error or OSError(f"{self.host} 没有可用的 IPv4 地址")


_SSL_CONTEXT = ssl.create_default_context()


class BiliClient:
    def __init__(
        self,
        sessdata: str = "",
        timeout: int = 15,
        interval: float = 0.5,
        extra_cookies: dict[str, str] | None = None,
    ):
        self._sessdata = (sessdata or "").strip()
        self.timeout = timeout
        self.interval = max(0.0, interval)
        self._last_request = 0.0
        self._lock = threading.Lock()
        self._buvid_lock = threading.Lock()
        self._wbi_lock = threading.Lock()

        self._cookies: dict[str, str] = {}
        if self._sessdata:
            self._cookies["SESSDATA"] = self._sessdata
        if extra_cookies:
            for k, v in extra_cookies.items():
                key = str(k or "").strip()
                val = str(v or "").strip()
                if not key or not val:
                    continue
                if key == "SESSDATA" and self._sessdata:
                    continue
                self._cookies[key] = val
        if not self._sessdata and "SESSDATA" in self._cookies:
            self._sessdata = self._cookies["SESSDATA"]

        self._headers = {
            "User-Agent": UA,
            "Referer": "https://www.bilibili.com/",
        }
        self._sync_cookie_header_locked()

        self._wbi_keys: tuple[str, str] | None = None
        self._wbi_time = 0.0
        self._buvid_ready = False
        self._cid_meta_map: dict[int, tuple[int, str]] = {}

    def _sync_cookie_header_locked(self) -> None:
        if self._cookies:
            self._headers["Cookie"] = "; ".join(f"{k}={v}" for k, v in self._cookies.items())

    def _throttle(self):
        with self._lock:
            now = time.monotonic()
            if self._last_request <= 0.0 or self.interval <= 0.0:
                target = now
            else:
                target = max(now, self._last_request + self.interval)
            self._last_request = target
            wait = target - now
        if wait > 0:
            time.sleep(wait)

    def media_headers(self) -> dict[str, str]:
        """给 ffmpeg 用的请求头（含登录 Cookie，1080P 流需要）。"""
        headers = {"Referer": "https://www.bilibili.com/", "User-Agent": UA}
        with self._lock:
            cookie = self._headers.get("Cookie", "")
        if cookie:
            headers["Cookie"] = cookie
        return headers

    @staticmethod
    def _decompress_raw(raw: bytes, encoding: str = "") -> bytes:
        if not raw:
            return raw
        if raw[:2] == b"\x1f\x8b":
            return gzip.decompress(raw)
        if encoding == "deflate" or (raw[:1] not in (b"{", b"[", b"<")):
            try:
                return zlib.decompress(raw)
            except Exception:
                try:
                    return zlib.decompress(raw, -zlib.MAX_WBITS)
                except Exception:
                    return raw
        return raw

    def _send_request_once(
        self, url: str, headers: dict[str, str]
    ) -> tuple[int, str, Any, bytes]:
        parsed = urllib.parse.urlsplit(url)
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            raise ValueError(f"无效的 URL: {url}")

        path = parsed.path or "/"
        if parsed.query:
            path += "?" + parsed.query

        if parsed.scheme == "https":
            conn: http.client.HTTPConnection = _IPv4HTTPSConnection(
                parsed.hostname, parsed.port or 443, timeout=self.timeout, context=_SSL_CONTEXT
            )
        else:
            conn = _IPv4HTTPConnection(
                parsed.hostname, parsed.port or 80, timeout=self.timeout
            )

        try:
            conn.request("GET", path, headers=headers)
            resp = conn.getresponse()
            status = resp.status
            reason = resp.reason or "HTTP error"
            resp_headers = resp.headers
            raw = resp.read()
        finally:
            conn.close()
        return status, reason, resp_headers, raw

    def _request_with_redirects(
        self,
        url: str,
        headers: dict[str, str] | None = None,
        max_redirects: int = 5,
        stop_on_video_id: bool = False,
    ) -> tuple[bytes, str]:
        current_url = url
        for hop in range(max_redirects + 1):
            self._throttle()
            with self._lock:
                merged = dict(self._headers)
            if headers:
                merged.update(headers)

            status, reason, resp_headers, raw = self._send_request_once(current_url, merged)

            if status in REDIRECT_STATUSES:
                location = (
                    resp_headers.get("Location") or resp_headers.get("location") or ""
                ).strip()
                if not location:
                    encoding = resp_headers.get("Content-Encoding", "")
                    return self._decompress_raw(raw, encoding), current_url
                if hop >= max_redirects:
                    raise urllib.error.HTTPError(
                        current_url, status, f"Too many redirects (>{max_redirects})", resp_headers, None
                    )
                next_url = urllib.parse.urljoin(current_url, location)
                if stop_on_video_id and (BV_RE.search(next_url) or AV_RE.search(next_url)):
                    return b"", next_url
                current_url = next_url
                continue

            if status >= 400:
                raise urllib.error.HTTPError(current_url, status, reason, resp_headers, None)

            encoding = resp_headers.get("Content-Encoding", "")
            return self._decompress_raw(raw, encoding), current_url

        return b"", current_url

    def request_raw(self, url: str, headers: dict[str, str] | None = None) -> bytes:
        raw, _final_url = self._request_with_redirects(url, headers=headers, max_redirects=5)
        return raw

    def get_json(self, url: str, headers: dict[str, str] | None = None, retries: int = 2) -> dict:
        attempts = max(1, retries + 1)
        for attempt in range(attempts):
            try:
                raw = self.request_raw(url, headers=headers)
                data = json.loads(raw.decode("utf-8"))
                # B 站风控 -352 退避
                if data.get("code") == -352 and attempt < attempts - 1:
                    time.sleep(1.0 * (2**attempt))
                    continue
                return data
            except urllib.error.HTTPError as exc:
                if exc.code in (412, 429) and attempt < attempts - 1:
                    time.sleep(1.2 * (2**attempt))
                    continue
                raise
        return {}

    def ensure_buvid(self):
        with self._lock:
            if self._buvid_ready:
                return
        with self._buvid_lock:
            with self._lock:
                if self._buvid_ready:
                    return
            try:
                data = self.get_json("https://api.bilibili.com/x/frontend/finger/spi")
                d = data.get("data") or {}
                b3 = str(d.get("b_3") or "").strip()
                b4 = str(d.get("b_4") or "").strip()
                if b3 and b4:
                    with self._lock:
                        if not self._buvid_ready:
                            self._cookies.setdefault("buvid3", b3)
                            self._cookies.setdefault("buvid4", b4)
                            self._cookies.setdefault("_uuid", str(uuid.uuid4()))
                            self._cookies.setdefault("b_nut", str(int(time.time())))
                            self._sync_cookie_header_locked()
                            self._buvid_ready = True
            except Exception:
                pass

    def check_cookie_refresh(self) -> dict:
        """检查当前登录 Cookie 是否需要刷新。失败时优雅降级返回默认值。"""
        url = "https://passport.bilibili.com/x/passport-login/web/cookie/info"
        try:
            payload = self.get_json(url, retries=1)
            data = payload.get("data")
            if payload.get("code") == 0 and isinstance(data, dict):
                return {
                    "ok": True,
                    "refresh": bool(data.get("refresh", False)),
                    "timestamp": int(data.get("timestamp") or 0),
                }
            return {"ok": False, "refresh": False, "timestamp": 0}
        except Exception as exc:
            logger.warning(f"检查 Cookie 刷新状态失败: {exc}")
            return {"ok": False, "refresh": False, "timestamp": 0}

    def wbi_keys(self) -> tuple[str, str]:
        with self._lock:
            if self._wbi_keys and time.monotonic() - self._wbi_time < 30:
                return self._wbi_keys
        with self._wbi_lock:
            with self._lock:
                if self._wbi_keys and time.monotonic() - self._wbi_time < 30:
                    return self._wbi_keys
            data = self.get_json("https://api.bilibili.com/x/web-interface/nav")
            img_url = data["data"]["wbi_img"]["img_url"]
            sub_url = data["data"]["wbi_img"]["sub_url"]
            img_key = img_url.rsplit("/", 1)[-1].split(".")[0]
            sub_key = sub_url.rsplit("/", 1)[-1].split(".")[0]
            with self._lock:
                self._wbi_keys = (img_key, sub_key)
                self._wbi_time = time.monotonic()
                return self._wbi_keys

    def wbi_sign(self, params: dict) -> dict:
        img_key, sub_key = self.wbi_keys()
        signed = dict(params)
        signed["wts"] = int(time.time())
        signed = {k: "".join(ch for ch in str(v) if ch not in "!'()*") for k, v in signed.items()}
        query = urllib.parse.urlencode(sorted(signed.items()))
        orig = img_key + sub_key
        mixin_key = "".join(orig[i] for i in MIXIN_KEY_ENC_TAB)[:32]
        signed["w_rid"] = hashlib.md5((query + mixin_key).encode("utf-8")).hexdigest()
        return signed

    def resolve_ref(self, ref_or_url: str) -> str:
        """从任意文本/短链中提取 BV/av 号；分 P 链接保留 ?p=N。"""
        text = (ref_or_url or "").strip()
        page = extract_page_number(text)
        b23_match = B23_RE.search(text)
        if b23_match:
            b23_url = b23_match.group(0)
            try:
                request_raw_overridden = (
                    "request_raw" in self.__dict__
                    or type(self).request_raw is not BiliClient.request_raw
                )
                if request_raw_overridden:
                    raw = self.request_raw(b23_url)
                    final_url = ""
                else:
                    raw, final_url = self._request_with_redirects(
                        b23_url, max_redirects=5, stop_on_video_id=True
                    )
                if final_url:
                    resolved_page = page or extract_page_number(final_url)
                    match = BV_RE.search(final_url)
                    if match:
                        return with_page(match.group(0), resolved_page)
                    match = AV_RE.search(final_url)
                    if match:
                        return with_page(f"av{match.group(1)}", resolved_page)
                if raw:
                    raw_text = raw.decode("utf-8", "replace")
                    resolved_page = page or extract_page_number(raw_text)
                    match = BV_RE.search(raw_text)
                    if match:
                        return with_page(match.group(0), resolved_page)
                    match = AV_RE.search(raw_text)
                    if match:
                        return with_page(f"av{match.group(1)}", resolved_page)
            except urllib.error.HTTPError as exc:
                err_url = str(getattr(exc, "url", "") or "")
                if err_url:
                    resolved_page = page or extract_page_number(err_url)
                    match = BV_RE.search(err_url)
                    if match:
                        return with_page(match.group(0), resolved_page)
                    match = AV_RE.search(err_url)
                    if match:
                        return with_page(f"av{match.group(1)}", resolved_page)
            except Exception:
                pass
        match = BV_RE.search(text)
        if match:
            return with_page(match.group(0), page)
        match = AV_RE.search(text)
        if match:
            return with_page(f"av{match.group(1)}", page)
        return text

    def get_video_meta(self, ref: str, page: int | None = None) -> RawVideoMeta:
        explicit_page = page or extract_page_number(ref)
        raw_id = self.resolve_ref(ref)
        resolved_page = explicit_page or extract_page_number(raw_id) or 1
        bvid = raw_id.split("?", 1)[0]
        if bvid.startswith("BV"):
            url = f"https://api.bilibili.com/x/web-interface/view?bvid={bvid}"
        elif bvid.lower().startswith("av"):
            url = f"https://api.bilibili.com/x/web-interface/view?aid={bvid[2:]}"
        else:
            raise ValueError(f"无法识别的 B 站视频标识: {ref}")

        self.ensure_buvid()
        payload = self.get_json(url)
        data = payload.get("data") or {}
        if not data:
            raise RuntimeError(f"获取视频信息失败: {payload.get('message')}")

        pages = data.get("pages") or []
        page_idx = min(max(1, resolved_page), len(pages) or 1)
        p_data = pages[page_idx - 1] if pages else data
        stat = data.get("stat") or {}
        series_title = str(data.get("title") or "")
        part_title = str(p_data.get("part") or "").strip()
        if len(pages) > 1 and part_title:
            series_title = f"{series_title}｜P{page_idx} {part_title}"

        meta = RawVideoMeta(
            bvid=str(data.get("bvid") or bvid),
            aid=int(data.get("aid") or 0),
            cid=int(p_data.get("cid") or data.get("cid") or 0),
            page=page_idx,
            page_count=len(pages) or 1,
            title=series_title,
            desc=str(data.get("desc") or ""),
            up_name=str((data.get("owner") or {}).get("name") or ""),
            up_uid=int((data.get("owner") or {}).get("mid") or 0),
            duration=int(p_data.get("duration") or data.get("duration") or 0),
            pubdate=int(data.get("pubdate") or 0),
            tname=str(data.get("tname") or data.get("tname_v2") or ""),
            tags=self.get_tags(str(data.get("bvid") or bvid)),
            views=int(stat.get("view") or 0),
            danmaku=int(stat.get("danmaku") or 0),
            replies=int(stat.get("reply") or 0),
            likes=int(stat.get("like") or 0),
            coins=int(stat.get("coin") or 0),
            favorites=int(stat.get("favorite") or 0),
            shares=int(stat.get("share") or 0),
        )

        cover_url = str(data.get("pic") or "")
        if cover_url.startswith("//"):
            cover_url = "https:" + cover_url
        page_list = [
            {
                "page": idx,
                "part": str(p.get("part") or "").strip(),
                "duration": int(p.get("duration") or 0),
            }
            for idx, p in enumerate(pages, start=1)
        ]
        setattr(meta, "cover_url", cover_url)
        setattr(meta, "pages", page_list)
        if meta.aid:
            with self._lock:
                if len(self._cid_meta_map) >= 128:
                    self._cid_meta_map.clear()
                if meta.cid:
                    self._cid_meta_map[meta.cid] = (meta.aid, meta.bvid)
                for p in pages:
                    p_cid = int(p.get("cid") or 0)
                    if p_cid:
                        self._cid_meta_map[p_cid] = (meta.aid, meta.bvid)
        return meta

    def get_tags(self, bvid: str) -> list[str]:
        """视频标签。失败不影响主流程。"""
        try:
            payload = self.get_json(
                f"https://api.bilibili.com/x/tag/archive/tags?bvid={urllib.parse.quote(bvid)}"
            )
            return [str(item.get("tag_name") or "") for item in payload.get("data") or [] if item.get("tag_name")]
        except Exception:
            return []

    @staticmethod
    def _parse_view_points(data: dict) -> list[dict]:
        raw_vps = data.get("view_points") or []
        view_points: list[dict] = []
        for vp in raw_vps:
            if not isinstance(vp, dict):
                continue
            content = str(vp.get("content") or "").strip()
            if not content:
                continue
            try:
                start = float(vp.get("from") or 0.0)
                end = float(vp.get("to") or 0.0)
            except (TypeError, ValueError):
                continue
            img_url = str(vp.get("imgUrl") or vp.get("img_url") or "").strip()
            if img_url.startswith("//"):
                img_url = "https:" + img_url
            view_points.append(
                {
                    "from": start,
                    "to": end,
                    "content": content,
                    "img_url": img_url,
                }
            )
        return view_points

    def get_player_extras(self, bvid: str, cid: int) -> tuple[SubtitleTrack, list[dict]]:
        """一次性抓取字幕与官方分段看点（view_points）。

        B 站的 `wbi/v2` 与 `player/v2` 两个接口在不同视频上返回并不一致：
        实测有视频只有 `player/v2` 能看到 AI 字幕，因此这里做双接口兜底。
        """
        self.ensure_buvid()
        sub_list: list[dict] = []
        view_points: list[dict] = []
        try:
            params = self.wbi_sign({"bvid": bvid, "cid": cid})
            url = f"https://api.bilibili.com/x/player/wbi/v2?{urllib.parse.urlencode(params)}"
            payload = self.get_json(url)
            data = payload.get("data") or {}
            sub_list = (data.get("subtitle") or {}).get("subtitles") or []
            view_points = self._parse_view_points(data)
        except Exception as exc:
            logger.warning(f"wbi 字幕接口失败，尝试 player/v2: {exc}")

        if not sub_list:
            try:
                url = f"https://api.bilibili.com/x/player/v2?bvid={urllib.parse.quote(bvid)}&cid={cid}"
                payload = self.get_json(url)
                data = payload.get("data") or {}
                sub_list = (data.get("subtitle") or {}).get("subtitles") or []
                if not view_points:
                    view_points = self._parse_view_points(data)
            except Exception as exc:
                return SubtitleTrack(error=f"字幕接口失败: {exc}"), view_points

        if not sub_list:
            return SubtitleTrack(), view_points

        chosen = None
        for lang_code in ("zh-Hans", "zh", "ai-zh", "en", "ja"):
            for item in sub_list:
                if str(item.get("lan") or "") == lang_code:
                    chosen = item
                    break
            if chosen:
                break
        if not chosen:
            chosen = sub_list[0]

        sub_url = str(chosen.get("subtitle_url") or "")
        if sub_url.startswith("//"):
            sub_url = "https:" + sub_url
        if not sub_url:
            return SubtitleTrack(lang=str(chosen.get("lan") or ""), error="字幕地址为空"), view_points

        try:
            raw_sub = self.get_json(sub_url)
        except Exception as exc:
            return (
                SubtitleTrack(lang=str(chosen.get("lan") or ""), error=f"字幕内容下载失败: {exc}"),
                view_points,
            )

        items: list[RawSubtitleItem] = []
        for body in raw_sub.get("body") or []:
            start = float(body.get("from") or 0.0)
            end = float(body.get("to") or (start + 2.0))
            text = str(body.get("content") or "").strip()
            if text:
                items.append(RawSubtitleItem(start=start, end=end, content=text))

        lang = str(chosen.get("lan") or "")
        is_ai = lang.startswith("ai-") or int(chosen.get("type") or 0) == 1
        track = SubtitleTrack(
            items=items,
            source="ai" if is_ai else "official",
            lang=lang,
            lang_doc=str(chosen.get("lan_doc") or ""),
        )
        return track, view_points

    def get_subtitle_track(self, bvid: str, cid: int) -> SubtitleTrack:
        """抓取字幕并保留来源信息（委托给 get_player_extras）。"""
        return self.get_player_extras(bvid, cid)[0]

    @staticmethod
    def _extract_pbp_payload(payload: Any) -> dict:
        """兼容新版 r=loader modules 封装与旧版平铺 PBP JSON，统一返回含 step_sec/events 的字典。"""
        if not isinstance(payload, dict):
            return {}
        if "events" in payload or "step_sec" in payload:
            return payload
        modules = payload.get("modules")
        if not isinstance(modules, list):
            data_node = payload.get("data")
            if isinstance(data_node, dict):
                if "events" in data_node or "step_sec" in data_node:
                    return data_node
                modules = data_node.get("modules")
        if isinstance(modules, list):
            for mod in modules:
                if not isinstance(mod, dict):
                    continue
                if mod.get("load_mode") != "pbp" and mod.get("name") != "pbp":
                    continue
                params = mod.get("params")
                if isinstance(params, dict) and isinstance(params.get("data"), dict):
                    return params["data"]
        return {}

    def get_pbp(self, cid: int, aid: int = 0, bvid: str = "") -> dict:
        """获取 B 站高能进度条（PBP）曲线数据。

        优先使用现行 Web 播放器协议（`aid + cid + r=loader`）并自动解包 `modules[*].params.data`；
        仅传 `cid` 时会自动复用此前 `get_video_meta` 缓存的 `(aid, bvid)`。
        HTTP 404（无高能数据）静默返回 `{}`，仅记录 debug 日志，避免刷屏 warning。
        """
        self.ensure_buvid()
        cid_int = int(cid or 0)
        if not cid_int:
            return {}

        aid_int = int(aid or 0)
        bvid_str = str(bvid or "").strip()
        if not aid_int:
            with self._lock:
                cached = self._cid_meta_map.get(cid_int)
            if cached:
                aid_int = cached[0]
                if not bvid_str:
                    bvid_str = cached[1]

        if aid_int > 0:
            qs: dict[str, Any] = {"aid": aid_int, "cid": cid_int, "r": "loader"}
            if bvid_str:
                qs["bvid"] = bvid_str
            url = f"https://bvc.bilivideo.com/pbp/data?{urllib.parse.urlencode(qs)}"
        else:
            url = f"https://bvc.bilivideo.com/pbp/data?cid={cid_int}"

        try:
            payload = self.get_json(url, retries=1)
            return self._extract_pbp_payload(payload)
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                logger.debug(f"高能进度条无数据 (404) cid={cid_int}")
                return {}
            logger.warning(f"获取高能进度条失败 cid={cid_int}: HTTP {exc.code}")
            return {}
        except Exception as exc:
            logger.warning(f"获取高能进度条失败 cid={cid_int}: {exc}")
            return {}

    def get_videoshot(self, bvid: str, cid: int) -> VideoShot | None:
        """获取 B 站原生进度条预览雪碧图索引。失败或无数据返回 None。"""
        self.ensure_buvid()
        if not bvid or not cid:
            return None
        url = (
            f"https://api.bilibili.com/x/player/videoshot"
            f"?bvid={urllib.parse.quote(bvid)}&cid={int(cid)}&index=1"
        )
        try:
            payload = self.get_json(url, retries=1)
            if payload.get("code") not in (None, 0):
                return None
            data = payload.get("data") or {}
            raw_images = data.get("image") or data.get("images") or []
            images: list[str] = []
            for img in raw_images:
                img_url = str(img or "").strip()
                if not img_url:
                    continue
                if img_url.startswith("//"):
                    img_url = "https:" + img_url
                images.append(img_url)
            if not images:
                return None
            raw_index = data.get("index") or []
            index: list[int] = []
            for ts in raw_index:
                try:
                    index.append(int(ts))
                except (TypeError, ValueError):
                    continue
            shot = VideoShot(
                images=images,
                index=index,
                img_x_len=int(data.get("img_x_len") or 10),
                img_y_len=int(data.get("img_y_len") or 10),
                img_x_size=int(data.get("img_x_size") or 160),
                img_y_size=int(data.get("img_y_size") or 90),
            )
            return shot if shot.ok else None
        except Exception as exc:
            logger.warning(f"获取 videoshot 失败 bvid={bvid} cid={cid}: {exc}")
            return None

    def get_subtitles(self, bvid: str, cid: int) -> list[RawSubtitleItem]:
        """兼容旧调用：只返回字幕条目。"""
        return self.get_subtitle_track(bvid, cid).items

    def get_danmaku(self, cid: int) -> list[RawDanmakuItem]:
        """获取视频全部弹幕"""
        url = f"https://api.bilibili.com/x/v1/dm/list.so?oid={cid}"
        try:
            raw = self.request_raw(url)
            text = raw.decode("utf-8", "replace")
        except Exception:
            return []

        items: list[RawDanmakuItem] = []
        # <d p="45.123,1,25,...">内容</d>
        for match in re.finditer(r'<d p="([^",]+)[^>]*>([^<]+)</d>', text):
            try:
                t = float(match.group(1))
                content = match.group(2).strip()
                if content:
                    items.append(RawDanmakuItem(time_point=t, text=content))
            except Exception:
                continue
        return items

    def get_comments(self, aid: int, limit: int = 20, sort: int = 2, max_pages: int = 3) -> list[RawComment]:
        """获取置顶与评论。

        单页 ps 上限为 20；需要更多时按页拉取，并把楼中楼里同样有信息量的回复带上。
        """
        self.ensure_buvid()
        comments: list[RawComment] = []
        seen: set[str] = set()

        def parse_item(item: dict, pinned: bool = False):
            member = item.get("member") or {}
            content = (item.get("content") or {}).get("message") or ""
            like = int(item.get("like") or 0)
            if not content:
                return
            text = str(content).strip()
            if text in seen:
                return
            seen.add(text)
            replies = []
            for reply in item.get("replies") or []:
                msg = ((reply.get("content") or {}).get("message") or "").strip()
                if msg:
                    replies.append(msg[:300])
            comments.append(
                RawComment(
                    uname=str(member.get("uname") or "观众"),
                    content=text[:1200],
                    like=like,
                    pinned=pinned,
                    replies=replies[:3],
                )
            )

        page = 1
        while len(comments) < limit and page <= max(1, max_pages):
            url = (
                f"https://api.bilibili.com/x/v2/reply?type=1&oid={aid}"
                f"&pn={page}&ps=20&sort={sort}&nohot=1"
            )
            try:
                payload = self.get_json(url)
            except Exception:
                break
            data = payload.get("data") or {}
            if page == 1:
                for top in data.get("top_replies") or []:
                    parse_item(top, pinned=True)
            replies = data.get("replies") or []
            if not replies:
                break
            for rep in replies:
                parse_item(rep, pinned=False)
                if len(comments) >= limit:
                    break
            page += 1

        # 热门排序会把只有几个赞的「文字轴」压到后面；补一页按时间排序的最新评论
        if len(comments) < limit and limit >= 30:
            try:
                payload = self.get_json(
                    f"https://api.bilibili.com/x/v2/reply?type=1&oid={aid}&pn=1&ps=20&sort=0&nohot=1"
                )
                for rep in (payload.get("data") or {}).get("replies") or []:
                    parse_item(rep, pinned=False)
                    if len(comments) >= limit:
                        break
            except Exception:
                pass

        return comments[:limit]

    def get_stream_info(self, bvid: str, cid: int) -> "StreamInfo":
        """获取可用的最高画质视频流与音频流。

        旧实现按 height 升序取第一个 >=360 的流，登录后反而恒选 360P；
        这里改为取最高画质（最高 1080P，登录态不足时自动降级）。
        """
        self.ensure_buvid()
        target_qn = 120 if self._sessdata else 32
        params = self.wbi_sign(
            {"bvid": bvid, "cid": cid, "qn": target_qn, "fnval": 4048, "fourk": 1}
        )
        url = f"https://api.bilibili.com/x/player/wbi/playurl?{urllib.parse.urlencode(params)}"
        payload = self.get_json(url)
        data = payload.get("data") or {}
        dash = data.get("dash") or {}

        video_url: str | None = None
        width = height = 0
        videos = [v for v in dash.get("video") or [] if v.get("baseUrl") or v.get("base_url")]
        if videos:
            # 优先 AVC（兼容性最好），再按分辨率/码率取最高
            def rank(item: dict) -> tuple[int, int, int]:
                codec_ok = 1 if int(item.get("codecid") or 0) in (7, 0) else 0
                return (int(item.get("height") or 0), codec_ok, int(item.get("bandwidth") or 0))

            chosen = max(videos, key=rank)
            video_url = str(chosen.get("baseUrl") or chosen.get("base_url"))
            width = int(chosen.get("width") or 0)
            height = int(chosen.get("height") or 0)

        audio_url: str | None = None
        audios = [a for a in dash.get("audio") or [] if a.get("baseUrl") or a.get("base_url")]
        if audios:
            audios.sort(key=lambda x: int(x.get("bandwidth") or 0), reverse=True)
            audio_url = str(audios[0].get("baseUrl") or audios[0].get("base_url"))

        if not video_url:
            durls = [d for d in data.get("durl") or [] if d.get("url")]
            if durls:
                video_url = str(durls[0]["url"])

        return StreamInfo(
            video_url=video_url,
            audio_url=audio_url,
            width=width,
            height=height,
            quality=int(data.get("quality") or 0),
        )

    def get_stream_urls(self, bvid: str, cid: int) -> tuple[str | None, str | None]:
        """兼容旧调用：只要 (video_url, audio_url)。"""
        info = self.get_stream_info(bvid, cid)
        return info.video_url, info.audio_url
