"""B 站认证、凭据持久化、扫码登录与 WBI/buvid 签名器（Auth）。

包含：
1. CredentialManager: `credentials.json` 持久化、热加载与标准 Cookie 字典导出；
2. BiliQrLoginService / QrCodeSession / PollResult / render_qr_png:
   本地二维码渲染（绝不外发第三方）+ crossDomain Set-Cookie 票据提取；
3. WbiSigner: 线程安全 WBI 密钥缓存（30s TTL）、参数签名、游客 buvid3/buvid4 懒加载与 Cookie 刷新检测。
"""

from __future__ import annotations

import hashlib
import http.cookiejar
import json
import threading
import time
import urllib.parse
import urllib.request
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from astrbot.api import logger

from core.bili.transport import (
    UA,
    BiliTransport,
    _IPv4HTTPConnection,
    _IPv4HTTPSConnection,
    _SSL_CONTEXT,
)

CREDENTIAL_FILE = "credentials.json"

QR_GENERATE_URL = "https://passport.bilibili.com/x/passport-login/web/qrcode/generate"
QR_POLL_URL = "https://passport.bilibili.com/x/passport-login/web/qrcode/poll"

MIXIN_KEY_ENC_TAB = [
    46, 47, 18, 2, 53, 8, 23, 32, 15, 50, 10, 31, 58, 3, 45, 35, 27, 43, 5, 49,
    33, 9, 42, 19, 29, 28, 14, 39, 12, 38, 41, 13, 37, 48, 7, 16, 24, 55, 40, 61,
    26, 17, 0, 1, 60, 51, 30, 4, 22, 25, 54, 21, 56, 59, 6, 63, 57, 62, 11, 36,
    20, 34, 44, 52,
]


# =====================================================================
# 1. 本地凭据持久化管理 (CredentialManager)
# =====================================================================


class CredentialManager:
    """读写 `credentials.json` 并提供热重载与标准 Cookie 导出。"""

    def __init__(self, data_dir: Path | str):
        self.data_dir = Path(data_dir)
        self.file_path = self.data_dir / CREDENTIAL_FILE
        self._cached: dict[str, str] = {}
        self.reload()

    def reload(self) -> None:
        """从磁盘重新加载凭据。"""
        if self.file_path.exists():
            try:
                content = self.file_path.read_text(encoding="utf-8")
                parsed = json.loads(content)
                self._cached = parsed if isinstance(parsed, dict) else {}
            except Exception as exc:
                logger.error(f"加载凭据文件失败: {exc}")
                self._cached = {}
        else:
            self._cached = {}

    def get_sessdata(self) -> str:
        return str(self._cached.get("sessdata") or self._cached.get("SESSDATA") or "").strip()

    def get_bili_jct(self) -> str:
        return str(self._cached.get("bili_jct") or "").strip()

    def get_dedeuserid(self) -> str:
        return str(
            self._cached.get("dedeuserid") or self._cached.get("DedeUserID") or ""
        ).strip()

    def get_refresh_token(self) -> str:
        return str(self._cached.get("refresh_token") or "").strip()

    def as_cookie_dict(self) -> dict[str, str]:
        """以 B 站标准 Cookie 名返回可用登录凭据字典（自动跳过空值）。"""
        cookies: dict[str, str] = {}
        sessdata = self.get_sessdata()
        if sessdata:
            cookies["SESSDATA"] = sessdata
        bili_jct = self.get_bili_jct()
        if bili_jct:
            cookies["bili_jct"] = bili_jct
        dedeuserid = self.get_dedeuserid()
        if dedeuserid:
            cookies["DedeUserID"] = dedeuserid
        return cookies

    def has_valid_credential(self) -> bool:
        return bool(self.get_sessdata())

    def save(self, credentials: dict[str, str]) -> None:
        """保存新凭据到磁盘。"""
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self._cached = dict(credentials)
        try:
            self.file_path.write_text(
                json.dumps(self._cached, indent=2, ensure_ascii=False),
                encoding="utf-8",
            )
            logger.info(f"B 站登录凭据已成功持久化至 {self.file_path}")
        except Exception as exc:
            logger.error(f"保存凭据文件失败: {exc}")

    def clear(self) -> None:
        """清除本地凭据。"""
        self._cached = {}
        if self.file_path.exists():
            try:
                self.file_path.unlink()
                logger.info("B 站登录凭据文件已清除")
            except Exception as exc:
                logger.warning(f"删除凭据文件失败: {exc}")


# =====================================================================
# 2. 二维码扫码登录 (BiliQrLoginService)
# =====================================================================


class _IPv4HTTPHandler(urllib.request.HTTPHandler):
    def http_open(self, req: urllib.request.Request):
        return self.do_open(_IPv4HTTPConnection, req)


class _IPv4HTTPSHandler(urllib.request.HTTPSHandler):
    def https_open(self, req: urllib.request.Request):
        return self.do_open(_IPv4HTTPSConnection, req, context=_SSL_CONTEXT)


@dataclass
class QrCodeSession:
    url: str
    qrcode_key: str
    qr_image_path: Path | None = None


@dataclass
class PollResult:
    code: int  # 0: 成功, 86101: 未扫码, 86090: 已扫码未确认, 86038: 二维码失效
    message: str
    credentials: dict[str, str] | None = None


def render_qr_png(data: str, out_dir: Path | str) -> Path | None:
    """在本地把登录链接渲染成二维码 PNG（含 qrcode_key 的链接绝不离开本机）。"""
    try:
        import qrcode  # type: ignore[import-not-found]
    except ImportError:
        logger.warning("未安装 qrcode 库，扫码登录仅提供文本链接（不会调用第三方服务）")
        return None
    try:
        out_path = Path(out_dir)
        out_path.mkdir(parents=True, exist_ok=True)
        digest = hashlib.sha1(data.encode("utf-8")).hexdigest()[:10]
        path = out_path / f"login_qr_{digest}.png"
        qrcode.make(data).save(path)
        return path
    except Exception as exc:
        logger.warning(f"本地二维码渲染失败，退化为文本链接: {exc}")
        return None


class BiliQrLoginService:
    """B 站 Web 端二维码登录与 crossDomain Set-Cookie 凭据提取服务。"""

    def __init__(self, timeout: int = 15, transport: BiliTransport | None = None):
        self.timeout = max(1, int(timeout))
        self._transport = transport

    def _get_json(self, url: str) -> dict[str, Any]:
        if self._transport is not None:
            return self._transport.get_json(
                url,
                headers={"User-Agent": UA, "Referer": "https://www.bilibili.com/"},
                retries=1,
            )
        opener = urllib.request.build_opener(_IPv4HTTPHandler(), _IPv4HTTPSHandler())
        req = urllib.request.Request(
            url,
            headers={"User-Agent": UA, "Referer": "https://www.bilibili.com/"},
        )
        with opener.open(req, timeout=self.timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))

    def request_qrcode(self, qr_dir: Path | None = None) -> QrCodeSession:
        """申请登录二维码；当提供 qr_dir 时尝试在本地渲染 PNG。"""
        data = self._get_json(QR_GENERATE_URL)
        if data.get("code") != 0:
            raise RuntimeError(f"申请登录二维码失败: {data.get('message')}")

        d = data.get("data") or {}
        url = str(d.get("url") or "")
        qrcode_key = str(d.get("qrcode_key") or "")
        if not url or not qrcode_key:
            raise RuntimeError("二维码生成返回数据异常")

        qr_path = render_qr_png(url, qr_dir) if qr_dir else None
        return QrCodeSession(url=url, qrcode_key=qrcode_key, qr_image_path=qr_path)

    def poll_status(self, qrcode_key: str) -> PollResult:
        """轮询二维码扫码状态。"""
        url = f"{QR_POLL_URL}?qrcode_key={urllib.parse.quote(qrcode_key)}"
        data = self._get_json(url)
        if data.get("code") != 0:
            return PollResult(code=-1, message=str(data.get("message") or "轮询请求失败"))

        d = data.get("data") or {}
        poll_code = int(d.get("code", -1))
        msg = str(d.get("message") or "")
        if poll_code != 0:
            return PollResult(code=poll_code, message=msg)

        target_url = str(d.get("url") or "")
        refresh_token = str(d.get("refresh_token") or "")
        credentials = self._extract_credentials(target_url, refresh_token)
        return PollResult(code=0, message="登录成功", credentials=credentials)

    def _extract_credentials(self, target_url: str, refresh_token: str) -> dict[str, str]:
        """从 crossDomain 响应头的 Set-Cookie 或回退 query 参数中提取完整凭据。"""
        cookies: dict[str, str] = {}

        if target_url and "crossDomain" in target_url:
            try:
                cj = http.cookiejar.CookieJar()
                opener = urllib.request.build_opener(
                    _IPv4HTTPHandler(),
                    _IPv4HTTPSHandler(),
                    urllib.request.HTTPCookieProcessor(cj),
                )
                req = urllib.request.Request(
                    target_url,
                    headers={"User-Agent": UA, "Referer": "https://passport.bilibili.com/"},
                )
                with opener.open(req, timeout=self.timeout):
                    pass
                for c in cj:
                    cookies[c.name] = c.value
            except Exception as exc:
                logger.warning(f"跟随 crossDomain 链接失败: {exc}")

        if target_url and not cookies.get("SESSDATA"):
            parsed = urllib.parse.urlparse(target_url)
            qs = urllib.parse.parse_qs(parsed.query)
            for k in ("SESSDATA", "bili_jct", "DedeUserID", "buvid3"):
                val = qs.get(k)
                if val:
                    cookies[k] = val[0]

        return {
            "sessdata": cookies.get("SESSDATA", ""),
            "bili_jct": cookies.get("bili_jct", ""),
            "dedeuserid": cookies.get("DedeUserID", ""),
            "refresh_token": refresh_token,
        }


# =====================================================================
# 3. WBI 签名器与 buvid 指纹管理 (WbiSigner)
# =====================================================================


class WbiSigner:
    """线程安全的 WBI 动态签名器、buvid3/buvid4 懒加载与 Cookie 刷新检测。"""

    def __init__(
        self,
        transport: BiliTransport,
        *,
        wbi_ttl: float = 30.0,
        get_json_fn: Callable[..., dict[str, Any]] | None = None,
    ):
        self.transport = transport
        self.wbi_ttl = max(1.0, float(wbi_ttl))
        self._get_json = get_json_fn or transport.get_json

        self._state_lock = threading.Lock()
        self._wbi_lock = threading.Lock()
        self._buvid_lock = threading.Lock()

        self._wbi_keys: tuple[str, str] | None = None
        self._wbi_time = 0.0
        self._buvid_ready = False

    def get_wbi_keys(self) -> tuple[str, str]:
        """获取并缓存 WBI img_key / sub_key（默认 30s TTL，线程安全防重复拉取）。"""
        with self._state_lock:
            if self._wbi_keys and time.monotonic() - self._wbi_time < self.wbi_ttl:
                return self._wbi_keys

        with self._wbi_lock:
            with self._state_lock:
                if self._wbi_keys and time.monotonic() - self._wbi_time < self.wbi_ttl:
                    return self._wbi_keys

            data = self._get_json("https://api.bilibili.com/x/web-interface/nav")
            wbi_img = (data.get("data") or {}).get("wbi_img") or {}
            img_url = str(wbi_img.get("img_url") or "")
            sub_url = str(wbi_img.get("sub_url") or "")
            img_key = img_url.rsplit("/", 1)[-1].split(".")[0]
            sub_key = sub_url.rsplit("/", 1)[-1].split(".")[0]
            if len(img_key + sub_key) < 64:
                raise RuntimeError("获取 WBI 密钥失败或长度异常")

            with self._state_lock:
                self._wbi_keys = (img_key, sub_key)
                self._wbi_time = time.monotonic()
                return self._wbi_keys

    def sign(self, params: dict[str, Any]) -> dict[str, str]:
        """为请求参数附加 wts 与 w_rid 签名。"""
        img_key, sub_key = self.get_wbi_keys()
        signed: dict[str, Any] = dict(params)
        signed["wts"] = int(time.time())
        cleaned = {
            str(k): "".join(ch for ch in str(v) if ch not in "!'()*")
            for k, v in signed.items()
        }
        query = urllib.parse.urlencode(sorted(cleaned.items()))
        orig = img_key + sub_key
        mixin_key = "".join(orig[i] for i in MIXIN_KEY_ENC_TAB)[:32]
        cleaned["w_rid"] = hashlib.md5((query + mixin_key).encode("utf-8")).hexdigest()
        return cleaned

    def ensure_buvid(self) -> None:
        """懒加载游客指纹 buvid3/buvid4/_uuid/b_nut 并写入传输层 Cookie（线程安全）。"""
        with self._state_lock:
            if self._buvid_ready:
                return

        with self._buvid_lock:
            with self._state_lock:
                if self._buvid_ready:
                    return
            try:
                data = self._get_json("https://api.bilibili.com/x/frontend/finger/spi")
                d = data.get("data") or {}
                b3 = str(d.get("b_3") or "").strip()
                b4 = str(d.get("b_4") or "").strip()
                if b3 and b4:
                    self.transport.set_cookies(
                        {
                            "buvid3": b3,
                            "buvid4": b4,
                            "_uuid": str(uuid.uuid4()),
                            "b_nut": str(int(time.time())),
                        },
                        overwrite=False,
                    )
                    with self._state_lock:
                        self._buvid_ready = True
            except Exception as exc:
                logger.debug(f"获取 buvid 指纹失败（将忽略继续）: {exc}")

    def check_cookie_refresh(self) -> dict[str, Any]:
        """检查当前登录 Cookie 是否需要刷新；失败时优雅降级返回默认值。"""
        url = "https://passport.bilibili.com/x/passport-login/web/cookie/info"
        try:
            payload = self._get_json(url, retries=1)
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


__all__ = [
    "CREDENTIAL_FILE",
    "QR_GENERATE_URL",
    "QR_POLL_URL",
    "MIXIN_KEY_ENC_TAB",
    "CredentialManager",
    "QrCodeSession",
    "PollResult",
    "render_qr_png",
    "BiliQrLoginService",
    "WbiSigner",
]
