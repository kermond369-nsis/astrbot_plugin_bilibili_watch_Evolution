"""B 站底层 HTTP 传输层（BiliTransport）。

职责：
1. 强制走 IPv4 连接（_IPv4HTTPConnection / _IPv4HTTPSConnection），避免无 IPv6 出口时的长时间超时假死；
2. 线程安全的请求节流（interval）与 Cookie/Header 管理；
3. 支持 301/302/303/307/308 安全重定向（最多 5 跳，支持相对 Location 与提前命中停止条件）；
4. 自动处理 gzip / deflate 响应解压（且避免误破坏二进制 pvdata / 图片流）；
5. 对 HTTP 412/429 及 B 站风控码 -352 执行带抖动的指数退避重试（绝不重试 400/404）。
"""

from __future__ import annotations

import gzip
import http.client
import json
import random
import socket
import ssl
import threading
import time
import urllib.error
import urllib.parse
import zlib
from typing import Any, Callable

from astrbot.api import logger

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36"
)

REDIRECT_STATUSES = (301, 302, 303, 307, 308)
RETRYABLE_HTTP_STATUSES = (412, 429)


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


class BiliTransport:
    """线程安全的 B 站 IPv4 HTTP/HTTPS 传输客户端。"""

    def __init__(
        self,
        timeout: int = 15,
        interval: float = 0.5,
        cookies: dict[str, str] | None = None,
        headers: dict[str, str] | None = None,
    ):
        self.timeout = max(1, int(timeout))
        self.interval = max(0.0, float(interval))
        self._last_request = 0.0
        self._lock = threading.Lock()

        self._cookies: dict[str, str] = {}
        self._headers: dict[str, str] = {
            "User-Agent": UA,
            "Referer": "https://www.bilibili.com/",
        }
        if headers:
            for k, v in headers.items():
                key = str(k or "").strip()
                val = str(v or "").strip()
                if key and val:
                    self._headers[key] = val
        if cookies:
            self.set_cookies(cookies, overwrite=True)

    def _sync_cookie_header_locked(self) -> None:
        if self._cookies:
            self._headers["Cookie"] = "; ".join(f"{k}={v}" for k, v in self._cookies.items())
        else:
            self._headers.pop("Cookie", None)

    def set_cookies(self, cookies: dict[str, str], *, overwrite: bool = True) -> None:
        """线程安全地写入 Cookie 并同步 Cookie 请求头。"""
        with self._lock:
            for k, v in cookies.items():
                key = str(k or "").strip()
                val = str(v or "").strip()
                if not key or not val:
                    continue
                if overwrite or key not in self._cookies:
                    self._cookies[key] = val
            self._sync_cookie_header_locked()

    def get_cookies(self) -> dict[str, str]:
        with self._lock:
            return dict(self._cookies)

    def get_headers(self) -> dict[str, str]:
        with self._lock:
            return dict(self._headers)

    def get_cookie_header(self) -> str:
        with self._lock:
            return self._headers.get("Cookie", "")

    def _throttle(self) -> None:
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

    @staticmethod
    def _decompress_raw(raw: bytes, encoding: str = "") -> bytes:
        if not raw:
            return raw
        enc = (encoding or "").lower().strip()

        if "gzip" in enc or raw[:2] == b"\x1f\x8b":
            try:
                return gzip.decompress(raw)
            except Exception:
                return raw

        if "deflate" in enc:
            try:
                return zlib.decompress(raw)
            except Exception:
                try:
                    return zlib.decompress(raw, -zlib.MAX_WBITS)
                except Exception:
                    return raw

        # B 站弹幕接口 dm/list.so 有时不带 Content-Encoding，但返回裸 deflate 压缩的 XML；
        # 仅在解压结果明显为 XML/JSON 文本时采纳，避免误把 pvdata/图片等二进制内容破坏。
        if not enc and raw[:1] not in (b"{", b"[", b"<"):
            for wbits in (zlib.MAX_WBITS, -zlib.MAX_WBITS):
                try:
                    out = zlib.decompress(raw, wbits)
                except Exception:
                    continue
                head = out.lstrip()[:8]
                if head.startswith((b"<?xml", b"<i", b"{", b"[")):
                    return out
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
                parsed.hostname,
                parsed.port or 443,
                timeout=self.timeout,
                context=_SSL_CONTEXT,
            )
        else:
            conn = _IPv4HTTPConnection(
                parsed.hostname,
                parsed.port or 80,
                timeout=self.timeout,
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

    def resolve_redirect(
        self,
        url: str,
        headers: dict[str, str] | None = None,
        max_redirects: int = 5,
        stop_predicate: Callable[[str], bool] | None = None,
    ) -> tuple[str, bytes]:
        """沿 IPv4 连接跟随 301/302/303/307/308 重定向（最多 max_redirects 跳），返回 (final_url, raw_bytes)。"""
        current_url = url
        max_hops = max(0, int(max_redirects))
        for hop in range(max_hops + 1):
            self._throttle()
            merged = self.get_headers()
            if headers:
                merged.update(headers)

            status, reason, resp_headers, raw = self._send_request_once(current_url, merged)

            if status in REDIRECT_STATUSES:
                location = (
                    resp_headers.get("Location") or resp_headers.get("location") or ""
                ).strip()
                if not location:
                    encoding = resp_headers.get("Content-Encoding", "")
                    return current_url, self._decompress_raw(raw, encoding)
                if hop >= max_hops:
                    raise urllib.error.HTTPError(
                        current_url,
                        status,
                        f"Too many redirects (>{max_hops})",
                        resp_headers,
                        None,
                    )
                next_url = urllib.parse.urljoin(current_url, location)
                if stop_predicate is not None and stop_predicate(next_url):
                    return next_url, b""
                current_url = next_url
                continue

            if status >= 400:
                raise urllib.error.HTTPError(current_url, status, reason, resp_headers, None)

            encoding = resp_headers.get("Content-Encoding", "")
            return current_url, self._decompress_raw(raw, encoding)

        return current_url, b""

    def request_raw(self, url: str, headers: dict[str, str] | None = None) -> bytes:
        """发起 GET 请求（自动处理重定向与解压）并返回原始字节。"""
        _final_url, raw = self.resolve_redirect(url, headers=headers, max_redirects=5)
        return raw

    @staticmethod
    def _backoff_seconds(base: float, attempt: int) -> float:
        delay = base * (2**attempt)
        jitter = random.uniform(0.0, 0.35 * delay)
        return delay + jitter

    def get_json(
        self,
        url: str,
        headers: dict[str, str] | None = None,
        retries: int = 2,
        *,
        request_fn: Callable[[str, dict[str, str] | None], bytes] | None = None,
    ) -> dict[str, Any]:
        """获取 JSON 响应；仅对 HTTP 412/429 与风控码 -352 进行带抖动指数退避重试，绝不重试 400/404。"""
        attempts = max(1, int(retries) + 1)
        fetcher = request_fn or self.request_raw

        for attempt in range(attempts):
            try:
                raw = fetcher(url, headers)
                data = json.loads(raw.decode("utf-8"))
                if isinstance(data, dict) and data.get("code") == -352 and attempt < attempts - 1:
                    wait_s = self._backoff_seconds(1.0, attempt)
                    logger.debug(f"命中 B 站 -352 风控，退避 {wait_s:.2f}s 后重试 ({attempt + 1}/{attempts - 1})")
                    time.sleep(wait_s)
                    continue
                return data
            except urllib.error.HTTPError as exc:
                if exc.code in RETRYABLE_HTTP_STATUSES and attempt < attempts - 1:
                    wait_s = self._backoff_seconds(1.2, attempt)
                    logger.debug(f"HTTP {exc.code} 限流，退避 {wait_s:.2f}s 后重试 ({attempt + 1}/{attempts - 1})")
                    time.sleep(wait_s)
                    continue
                raise
        return {}


__all__ = [
    "UA",
    "REDIRECT_STATUSES",
    "RETRYABLE_HTTP_STATUSES",
    "_IPv4HTTPConnection",
    "_IPv4HTTPSConnection",
    "_SSL_CONTEXT",
    "BiliTransport",
]
