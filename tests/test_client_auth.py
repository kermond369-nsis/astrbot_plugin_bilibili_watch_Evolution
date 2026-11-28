"""BiliClient、UP/卡片提取器、凭据管理与 ASR 时间戳离线单元测试。

全离线运行（零真实网络请求），依赖 `tests/stub` 替代 astrbot 运行时。
"""

from __future__ import annotations

import ast
import gzip
import io
import json
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

STUB_ROOT = PROJECT_ROOT / "tests" / "stub"
if str(STUB_ROOT) not in sys.path:
    sys.path.insert(0, str(STUB_ROOT))

from core.asr.base import ASRResult
from core.asr.engine_mimo import MimoASREngine
from core.asr.engine_openai_compatible import OpenAICompatibleASREngine
from core.auth.credential_manager import CredentialManager
from core.client import bili_client
from core.client.bili_client import BiliClient, VideoShot
from core.client.card_extractor import extract_bilibili_card_url
from core.client.up_extractor import fetch_up_profile, normalize_up_query


# =====================================================================
# 辅助：离线 HTTP 响应模拟器
# =====================================================================


class _FakeHeaders(dict):
    def get(self, key, default=None):
        for k, v in self.items():
            if k.lower() == key.lower():
                return v
        return default


class _FakeHTTPResponse:
    def __init__(self, status: int, body: bytes = b"", headers: dict | None = None, reason: str = "OK"):
        self.status = status
        self._body = body
        self.headers = _FakeHeaders(headers or {})
        self.reason = reason

    def read(self) -> bytes:
        return self._body


class _FakeURLOpenResp:
    def __init__(self, payload: dict):
        self._raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")

    def read(self) -> bytes:
        return self._raw

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


def _make_fake_conn_factory(routes: dict[str, tuple[int, bytes, dict]], seen_urls: list[str], seen_headers: list[dict] | None = None):
    """构造可拦截 _IPv4HTTPConnection / _IPv4HTTPSConnection 的假连接工厂。"""

    def factory(scheme: str):
        class _FakeConn:
            def __init__(self, host, port=None, timeout=None, context=None):
                self.host = host
                self.port = port
                self.timeout = timeout
                self.context = context
                self._url = ""

            def request(self, method, path, headers=None):
                self._url = f"{scheme}://{self.host}{path}"
                seen_urls.append(self._url)
                if seen_headers is not None:
                    seen_headers.append(dict(headers or {}))

            def getresponse(self):
                if self._url not in routes:
                    return _FakeHTTPResponse(404, b"not found", {}, "Not Found")
                status, body, hdrs = routes[self._url]
                return _FakeHTTPResponse(status, body, hdrs)

            def close(self):
                pass

        return _FakeConn

    return factory("http"), factory("https")


# =====================================================================
# 1. up_extractor: wbi_sign dict -> urlencode
# =====================================================================


def test_up_extractor_wbi_urlencode():
    print(">>> [测试 1] up_extractor WBI 参数 urlencode 与投稿提取...")
    assert normalize_up_query("uid:123456") == "123456"
    assert normalize_up_query("https://space.bilibili.com/987654/video") == "987654"

    captured: list[tuple[str, dict | None]] = []
    client = BiliClient(interval=0.0)
    client._buvid_ready = False

    def fake_get_json(url: str, headers=None, retries=2):
        captured.append((url, headers))
        if "/finger/spi" in url:
            return {"code": 0, "data": {"b_3": "b3_val", "b_4": "b4_val"}}
        if "/web-interface/card" in url:
            return {
                "code": 0,
                "data": {
                    "card": {
                        "name": "测试UP主",
                        "sign": "简介测试",
                        "level_info": {"current_level": 6},
                        "fans": 42000,
                    },
                    "archive_count": 0,
                },
            }
        if "/web-interface/nav" in url:
            return {
                "code": 0,
                "data": {
                    "wbi_img": {
                        "img_url": "https://i0.hdslb.com/bfs/wbi/7cd084941338484aae1ad9425b84077c.png",
                        "sub_url": "https://i0.hdslb.com/bfs/wbi/4932caff0ff746eab6f01bf08b70ac45.png",
                    }
                },
            }
        if "/x/space/wbi/arc/search" in url:
            return {
                "code": 0,
                "data": {
                    "list": {"vlist": [{"title": "最新教程第1期"}, {"title": "最新教程第2期"}]},
                    "page": {"count": 12},
                },
            }
        raise AssertionError(f"未预期的 URL: {url}")

    client.get_json = fake_get_json  # type: ignore[method-assign]
    profile = fetch_up_profile(client, 12345)

    assert profile.name == "测试UP主"
    assert profile.level == 6
    assert profile.fans == 42000
    assert profile.archive_count == 12
    assert profile.recent_archives == ["最新教程第1期", "最新教程第2期"]

    arc_calls = [u for u, _ in captured if "/x/space/wbi/arc/search" in u]
    assert len(arc_calls) == 1
    arc_url = arc_calls[0]
    assert "{" not in arc_url and "'" not in arc_url, f"未正确 urlencode: {arc_url}"
    qs = urllib.parse.parse_qs(urllib.parse.urlsplit(arc_url).query)
    assert qs["mid"] == ["12345"]
    assert qs["ps"] == ["5"]
    assert qs["pn"] == ["1"]
    assert qs["order"] == ["pubdate"]
    assert "w_rid" in qs and "wts" in qs
    print("  -> up_extractor 测试通过！")


# =====================================================================
# 2. b23.tv 短链解析与 IPv4 安全重定向
# =====================================================================


def test_b23_resolve_and_redirects():
    print(">>> [测试 2] b23.tv 聊天文本提取、IPv4 301/302/307/308 重定向与 ?p=N 保留...")
    routes = {
        "https://b23.tv/chatshort": (
            302,
            b"",
            {"Location": "https://www.bilibili.com/video/BV1xx411c7m9?p=3&vd_source=abc"},
        ),
        "http://b23.tv/multihop": (
            301,
            b"",
            {"Location": "https://b23.tv/hop2"},
        ),
        "https://b23.tv/hop2": (
            307,
            b"",
            {"Location": "https://m.bilibili.com/video/av170001?p=4"},
        ),
        "https://b23.tv/nopage": (
            308,
            b"",
            {"Location": "https://www.bilibili.com/video/BV1AB411c7mD"},
        ),
        "https://b23.tv/html200": (
            200,
            b"<html>nav123 wav16 <a href='https://www.bilibili.com/video/BV199411c7mZ?p=5'>go</a></html>",
            {},
        ),
        "https://b23.tv/noavfp": (
            200,
            b"<html>nav123 fav456 wav16</html>",
            {},
        ),
        # 5 跳成功测试
        "https://b23.tv/r0": (302, b"", {"Location": "/r1"}),
        "https://b23.tv/r1": (301, b"", {"Location": "https://b23.tv/r2"}),
        "https://b23.tv/r2": (303, b"", {"Location": "https://b23.tv/r3"}),
        "https://b23.tv/r3": (307, b"", {"Location": "https://b23.tv/r4"}),
        "https://b23.tv/r4": (308, b"", {"Location": "https://b23.tv/r5"}),
        "https://b23.tv/r5": (200, gzip.compress(b'{"ok":true}'), {"Content-Encoding": "gzip"}),
        # 6 跳超限测试
        "https://b23.tv/loop0": (302, b"", {"Location": "https://b23.tv/loop1"}),
        "https://b23.tv/loop1": (302, b"", {"Location": "https://b23.tv/loop2"}),
        "https://b23.tv/loop2": (302, b"", {"Location": "https://b23.tv/loop3"}),
        "https://b23.tv/loop3": (302, b"", {"Location": "https://b23.tv/loop4"}),
        "https://b23.tv/loop4": (302, b"", {"Location": "https://b23.tv/loop5"}),
        "https://b23.tv/loop5": (302, b"", {"Location": "https://b23.tv/loop6"}),
    }
    seen: list[str] = []
    fake_http, fake_https = _make_fake_conn_factory(routes, seen)

    client = BiliClient(interval=0.0)
    with patch.object(bili_client, "_IPv4HTTPConnection", fake_http), patch.object(
        bili_client, "_IPv4HTTPSConnection", fake_https
    ):
        # 整段中文聊天文本里只摘取 b23.tv 短链，且保留跳转后的 ?p=3
        res = client.resolve_ref("帮我看看这个视频 https://b23.tv/chatshort 讲了啥！")
        assert res == "BV1xx411c7m9?p=3", f"实际: {res}"
        assert seen[-1] == "https://b23.tv/chatshort"

        # HTTP -> HTTPS 多跳 + av 号 + ?p=4
        res2 = client.resolve_ref("看 http://b23.tv/multihop")
        assert res2 == "av170001?p=4", f"实际: {res2}"

        # 输入短链自带 ?p=6，跳转目标无 ?p=，仍保留 ?p=6
        res3 = client.resolve_ref("https://b23.tv/nopage?p=6")
        assert res3 == "BV1AB411c7mD?p=6", f"实际: {res3}"

        # 200 HTML 兜底提取 BV + ?p=5
        res4 = client.resolve_ref("https://b23.tv/html200")
        assert res4 == "BV199411c7mZ?p=5", f"实际: {res4}"

        # 不把 nav123 / fav456 / wav16 误判为 av 号
        res5 = client.resolve_ref("https://b23.tv/noavfp")
        assert res5 == "https://b23.tv/noavfp", f"不应误提取 av: {res5}"

        # request_raw 5 跳重定向（含相对 Location 与 gzip 解压）应成功
        raw_ok = client.request_raw("https://b23.tv/r0")
        assert json.loads(raw_ok.decode("utf-8")) == {"ok": True}

        # request_raw 6 跳重定向应触发 HTTPError
        raised = False
        try:
            client.request_raw("https://b23.tv/loop0")
        except urllib.error.HTTPError as exc:
            raised = True
            assert exc.code == 302
        assert raised, "超过 5 次重定向应抛出 HTTPError"

    # 验证 monkeypatch request_raw 时 resolve_ref 依然只传 b23 URL 而非整句聊天
    called_with: list[str] = []
    client2 = BiliClient(interval=0.0)
    client2.request_raw = lambda u, headers=None: (called_with.append(u), b"BV1xx411c7m9?p=2")[1]  # type: ignore[method-assign]
    assert client2.resolve_ref("群友分享 https://b23.tv/xyz999 好看") == "BV1xx411c7m9?p=2"
    assert called_with == ["https://b23.tv/xyz999"]
    print("  -> b23.tv 短链与重定向测试通过！")


# =====================================================================
# 3. card_extractor 保留 ?p=N
# =====================================================================


def test_card_extractor_preserves_page():
    print(">>> [测试 3] card_extractor 卡片/引用/raw_message 保留 ?p=N...")
    # 1) Json 组件字典
    ev_json_dict = SimpleNamespace(
        message_obj=SimpleNamespace(
            message=[
                SimpleNamespace(
                    data={"meta": {"detail_1": {"qqdocurl": "https://www.bilibili.com/video/BV1xx411c7m9?p=3&vd_source=1"}}}
                )
            ]
        ),
        raw_message=None,
    )
    assert extract_bilibili_card_url(ev_json_dict) == "BV1xx411c7m9?p=3"

    # 2) Json 组件字符串中的 b23.tv + ?p=2
    ev_json_str = SimpleNamespace(
        message_obj=SimpleNamespace(
            message=[
                SimpleNamespace(
                    data=json.dumps({"meta": {"news": {"jumpUrl": "https://b23.tv/abc1234?p=2&share_source=copy"}}})
                )
            ]
        ),
        raw_message=None,
    )
    assert extract_bilibili_card_url(ev_json_str) == "https://b23.tv/abc1234?p=2"

    # 3) Reply 引用消息中的 XML (&amp;p=4)
    ev_reply_xml = SimpleNamespace(
        message_obj=SimpleNamespace(
            message=[
                SimpleNamespace(
                    chain=SimpleNamespace(
                        chain=[
                            SimpleNamespace(
                                text='<msg url="https://www.bilibili.com/video/BV1AB411c7mD?from=qq&amp;p=4"/>'
                            )
                        ]
                    )
                )
            ]
        ),
        raw_message=None,
    )
    assert extract_bilibili_card_url(ev_reply_xml) == "BV1AB411c7mD?p=4"

    # 4) raw_message 原始字符串（含 JSON 转义斜杠，且前方另一无关 URL 带有 ?p=9）
    ev_raw_str = SimpleNamespace(
        message_obj=SimpleNamespace(message=[]),
        raw_message=(
            '{"icon":"https:\\/\\/www.bilibili.com\\/favicon.ico?p=9",'
            '"qqdocurl":"https:\\/\\/www.bilibili.com\\/video\\/BV1CD411c7mE?p=5&vd=1"}'
        ),
    )
    assert extract_bilibili_card_url(ev_raw_str) == "BV1CD411c7mE?p=5"

    # 5) p=1 时不附带多余的 ?p=1
    ev_p1 = SimpleNamespace(
        message_obj=SimpleNamespace(message=[]),
        raw_message={"jumpUrl": "https://www.bilibili.com/video/BV1xx411c7m9?p=1"},
    )
    assert extract_bilibili_card_url(ev_p1) == "BV1xx411c7m9"

    # 6) av 号也保留 ?p=N
    ev_av = SimpleNamespace(
        message_obj=SimpleNamespace(message=[]),
        raw_message={"jumpUrl": "https://www.bilibili.com/video/av170001?p=7"},
    )
    assert extract_bilibili_card_url(ev_av) == "av170001?p=7"
    print("  -> card_extractor 测试通过！")


# =====================================================================
# 4. BiliClient 线程安全、extra_cookies、ensure_buvid、check_cookie_refresh、CredentialManager
# =====================================================================


def test_credential_manager_and_extra_cookies():
    print(">>> [测试 4] CredentialManager 新方法与 BiliClient extra_cookies...")
    with tempfile.TemporaryDirectory() as tmp:
        cm = CredentialManager(Path(tmp))
        assert cm.get_sessdata() == ""
        assert cm.get_bili_jct() == ""
        assert cm.get_dedeuserid() == ""
        assert cm.as_cookie_dict() == {}

        cm.save({
            "sessdata": "  sess_abc  ",
            "bili_jct": "jct_xyz",
            "dedeuserid": "10086",
            "refresh_token": "ref_tok",
        })
        cm2 = CredentialManager(Path(tmp))
        assert cm2.get_sessdata() == "sess_abc"
        assert cm2.get_bili_jct() == "jct_xyz"
        assert cm2.get_dedeuserid() == "10086"
        assert cm2.get_refresh_token() == "ref_tok"
        assert cm2.as_cookie_dict() == {
            "SESSDATA": "sess_abc",
            "bili_jct": "jct_xyz",
            "DedeUserID": "10086",
        }

        # 向后兼容构造 + extra_cookies 注入
        c_plain = BiliClient()
        assert "Cookie" not in c_plain._headers
        assert "Cookie" not in c_plain.media_headers()

        c_full = BiliClient(sessdata="sess_override", extra_cookies=cm2.as_cookie_dict())
        cookie = c_full._headers["Cookie"]
        assert "SESSDATA=sess_override" in cookie
        assert "bili_jct=jct_xyz" in cookie
        assert "DedeUserID=10086" in cookie
        assert cookie.count("SESSDATA=") == 1
        assert c_full.media_headers()["Cookie"] == cookie

        # 仅通过 extra_cookies 传入 SESSDATA 时，_sessdata 也同步识别
        c_dict_only = BiliClient(extra_cookies=cm2.as_cookie_dict())
        assert c_dict_only._sessdata == "sess_abc"
        assert "SESSDATA=sess_abc" in c_dict_only._headers["Cookie"]

        # 过滤空值
        c_sparse = BiliClient(sessdata="s1", extra_cookies={"bili_jct": "", "DedeUserID": "  ", "foo": "bar"})
        assert "bili_jct=" not in c_sparse._headers["Cookie"]
        assert "DedeUserID=" not in c_sparse._headers["Cookie"]
        assert "foo=bar" in c_sparse._headers["Cookie"]

        cm2.clear()
        assert not cm2.has_valid_credential()
    print("  -> CredentialManager 与 extra_cookies 测试通过！")


def test_thread_safety_no_deadlock():
    print(">>> [测试 5] BiliClient 并发线程安全（ensure_buvid / wbi_keys / _throttle 无死锁无重复拉取）...")
    spi_calls = 0
    nav_calls = 0
    counter_lock = threading.Lock()

    client = BiliClient(sessdata="s1", interval=0.02)

    def fake_request_raw(url: str, headers=None) -> bytes:
        nonlocal spi_calls, nav_calls
        # 模拟内部仍会走 _throttle + 读 _headers
        client._throttle()
        with client._lock:
            _ = dict(client._headers)
        time.sleep(0.02)
        if "/finger/spi" in url:
            with counter_lock:
                spi_calls += 1
            return json.dumps({"code": 0, "data": {"b_3": "B3TEST", "b_4": "B4TEST"}}).encode()
        if "/web-interface/nav" in url:
            with counter_lock:
                nav_calls += 1
            return json.dumps({
                "code": 0,
                "data": {
                    "wbi_img": {
                        "img_url": "https://i0.hdslb.com/bfs/wbi/7cd084941338484aae1ad9425b84077c.png",
                        "sub_url": "https://i0.hdslb.com/bfs/wbi/4932caff0ff746eab6f01bf08b70ac45.png",
                    }
                },
            }).encode()
        return b"{}"

    client.request_raw = fake_request_raw  # type: ignore[method-assign]

    def worker(idx: int):
        client.ensure_buvid()
        keys = client.wbi_keys()
        signed = client.wbi_sign({"bvid": f"BV1xx411c7m{idx}", "cid": idx})
        return keys, signed

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(worker, range(8)))

    assert len(results) == 8
    assert spi_calls == 1, f"并发 ensure_buvid 应只调用一次 /spi，实际: {spi_calls}"
    assert nav_calls == 1, f"并发 wbi_keys 应只调用一次 /nav，实际: {nav_calls}"
    assert "buvid3=B3TEST" in client._headers["Cookie"]
    assert "buvid4=B4TEST" in client._headers["Cookie"]
    assert "SESSDATA=s1" in client._headers["Cookie"]
    print("  -> BiliClient 线程安全测试通过！")


def test_check_cookie_refresh():
    print(">>> [测试 6] check_cookie_refresh 正常与降级分支...")
    client = BiliClient(sessdata="s1", interval=0.0)

    # 需要刷新
    client.get_json = lambda url, **kw: (
        {"code": 0, "data": {"refresh": True, "timestamp": 1730000000000}}
        if "passport.bilibili.com/x/passport-login/web/cookie/info" in url
        else {}
    )  # type: ignore[method-assign]
    r1 = client.check_cookie_refresh()
    assert r1 == {"ok": True, "refresh": True, "timestamp": 1730000000000}

    # 无需刷新
    client.get_json = lambda url, **kw: {"code": 0, "data": {"refresh": False, "timestamp": 1730000001000}}  # type: ignore[method-assign]
    r2 = client.check_cookie_refresh()
    assert r2 == {"ok": True, "refresh": False, "timestamp": 1730000001000}

    # 未登录 -101
    client.get_json = lambda url, **kw: {"code": -101, "message": "账号未登录"}  # type: ignore[method-assign]
    r3 = client.check_cookie_refresh()
    assert r3 == {"ok": False, "refresh": False, "timestamp": 0}

    # 网络异常优雅降级
    def boom(url, **kw):
        raise OSError("timeout")

    client.get_json = boom  # type: ignore[method-assign]
    r4 = client.check_cookie_refresh()
    assert r4 == {"ok": False, "refresh": False, "timestamp": 0}
    print("  -> check_cookie_refresh 测试通过！")


# =====================================================================
# 5. B 站原生信号：cover_url/pages、get_player_extras、get_pbp、get_videoshot、ensure_buvid 自动调用
# =====================================================================


def test_native_signals_and_auto_buvid():
    print(">>> [测试 7] 原生信号（cover_url/pages/view_points/pbp/videoshot）与 ensure_buvid 自动触发...")
    buvid_count = 0

    def make_client():
        nonlocal buvid_count
        c = BiliClient(sessdata="s1", interval=0.0)

        def tracked_ensure_buvid():
            nonlocal buvid_count
            buvid_count += 1
            c._buvid_ready = True

        c.ensure_buvid = tracked_ensure_buvid  # type: ignore[method-assign]
        return c

    # 7.1 get_video_meta: cover_url + pages + b23 跳转后 ?p=2 分P生效
    c1 = make_client()
    c1.resolve_ref = lambda ref: "BV1xx411c7m9?p=2"  # type: ignore[method-assign]

    def fake_meta_json(url: str, **kw):
        if "/web-interface/view" in url:
            return {
                "code": 0,
                "data": {
                    "bvid": "BV1xx411c7m9",
                    "aid": 170001,
                    "cid": 1001,
                    "title": "合集教程",
                    "desc": "简介",
                    "pic": "//i0.hdslb.com/bfs/archive/cover.jpg",
                    "owner": {"name": "UP", "mid": 7},
                    "duration": 300,
                    "pubdate": 1700000000,
                    "tname": "科技",
                    "stat": {"view": 100, "danmaku": 10, "reply": 5, "like": 20, "coin": 3, "favorite": 4, "share": 1},
                    "pages": [
                        {"cid": 1001, "part": "第一讲", "duration": 120},
                        {"cid": 1002, "part": "第二讲", "duration": 180},
                    ],
                },
            }
        if "/tag/archive/tags" in url:
            return {"code": 0, "data": [{"tag_name": "Python"}]}
        return {}

    c1.get_json = fake_meta_json  # type: ignore[method-assign]
    meta = c1.get_video_meta("https://b23.tv/shortp2")
    assert meta.page == 2
    assert meta.cid == 1002
    assert meta.duration == 180
    assert "P2 第二讲" in meta.title
    assert getattr(meta, "cover_url") == "https://i0.hdslb.com/bfs/archive/cover.jpg"
    assert getattr(meta, "pages") == [
        {"page": 1, "part": "第一讲", "duration": 120},
        {"page": 2, "part": "第二讲", "duration": 180},
    ]

    # 7.2 get_player_extras: 同时解析 SubtitleTrack 与 view_points，且支持 wbi/v2 -> player/v2 兜底
    c2 = make_client()
    c2.wbi_sign = lambda p: dict(p, w_rid="r", wts="1")  # type: ignore[method-assign]

    def fake_player_json(url: str, **kw):
        if "/x/player/wbi/v2" in url:
            return {
                "code": 0,
                "data": {
                    "subtitle": {"subtitles": []},
                    "view_points": [
                        {"from": 0, "to": 30, "content": "开场", "imgUrl": "//i0.hdslb.com/vp1.jpg"},
                        {"from": 30, "to": 120, "content": "核心演示", "img_url": "https://i0.hdslb.com/vp2.jpg"},
                    ],
                },
            }
        if "/x/player/v2" in url:
            return {
                "code": 0,
                "data": {
                    "subtitle": {
                        "subtitles": [
                            {"lan": "ai-zh", "lan_doc": "中文（自动生成）", "type": 1, "subtitle_url": "//aisub.hdslb.com/s.json"}
                        ]
                    }
                },
            }
        if "aisub.hdslb.com/s.json" in url:
            return {"body": [{"from": 1.0, "to": 3.5, "content": "大家好"}]}
        return {}

    c2.get_json = fake_player_json  # type: ignore[method-assign]
    track, vps = c2.get_player_extras("BV1xx411c7m9", 1002)
    assert track.ok and track.source == "ai" and track.lang == "ai-zh"
    assert len(track.items) == 1 and track.items[0].content == "大家好"
    assert vps == [
        {"from": 0.0, "to": 30.0, "content": "开场", "img_url": "https://i0.hdslb.com/vp1.jpg"},
        {"from": 30.0, "to": 120.0, "content": "核心演示", "img_url": "https://i0.hdslb.com/vp2.jpg"},
    ]
    # get_subtitle_track 委托给 get_player_extras
    track_only = c2.get_subtitle_track("BV1xx411c7m9", 1002)
    assert track_only.ok and track_only.items[0].content == "大家好"

    # 7.3 get_pbp: 旧版平铺、新版 r=loader 解包、cid->aid 缓存复用、404 静默无 warning
    c3 = make_client()
    c3.get_json = lambda url, **kw: (
        {"step_sec": 3, "events": {"default": [1.0, 5.5, 12.0]}}
        if "bvc.bilivideo.com/pbp/data?cid=1002" in url
        else {}
    )  # type: ignore[method-assign]
    pbp = c3.get_pbp(1002)
    assert pbp["step_sec"] == 3 and pbp["events"]["default"] == [1.0, 5.5, 12.0]

    # 新版 r=loader 协议（显式传 aid+bvid）
    loader_urls: list[str] = []

    def fake_pbp_loader(url: str, **kw):
        loader_urls.append(url)
        return {
            "modules": [
                {
                    "name": "pbp",
                    "load_mode": "pbp",
                    "params": {
                        "data": {
                            "step_sec": 9,
                            "events": {"default": [0, 1200.5, 8500.0, 300.0]},
                        }
                    },
                }
            ]
        }

    c3.get_json = fake_pbp_loader  # type: ignore[method-assign]
    pbp_new = c3.get_pbp(137649199, aid=80433022, bvid="BV1GJ411x7h7")
    assert pbp_new["step_sec"] == 9 and pbp_new["events"]["default"] == [0, 1200.5, 8500.0, 300.0]
    qs_pbp = urllib.parse.parse_qs(urllib.parse.urlsplit(loader_urls[-1]).query)
    assert qs_pbp["aid"] == ["80433022"]
    assert qs_pbp["cid"] == ["137649199"]
    assert qs_pbp["bvid"] == ["BV1GJ411x7h7"]
    assert qs_pbp["r"] == ["loader"]

    # 仅传 cid 时自动复用 get_video_meta 缓存的 (aid, bvid)（如 main.py 调用方式）
    c1_urls: list[str] = []

    def fake_c1_pbp(url: str, **kw):
        c1_urls.append(url)
        return {
            "modules": [
                {"name": "pbp", "load_mode": "pbp", "params": {"data": {"step_sec": 5, "events": {"default": [1, 9]}}}}
            ]
        }

    c1.get_json = fake_c1_pbp  # type: ignore[method-assign]
    pbp_cached = c1.get_pbp(meta.cid)
    assert pbp_cached["step_sec"] == 5 and pbp_cached["events"]["default"] == [1, 9]
    qs_cached = urllib.parse.parse_qs(urllib.parse.urlsplit(c1_urls[-1]).query)
    assert qs_cached["aid"] == ["170001"] and qs_cached["cid"] == ["1002"] and qs_cached["r"] == ["loader"]

    # HTTP 404 时静默返回 {}，不打 logger.warning（仅 debug）
    def raise_404(url: str, **kw):
        raise urllib.error.HTTPError(url, 404, "Not Found", {}, None)

    c3.get_json = raise_404  # type: ignore[method-assign]
    with patch.object(bili_client.logger, "warning") as mock_warn, patch.object(
        bili_client.logger, "debug"
    ) as mock_debug:
        assert c3.get_pbp(1002) == {}
        assert mock_warn.call_count == 0, "PBP 404 不应输出 warning 日志"
        assert mock_debug.call_count == 1

    # 非 404 的 HTTP 500 仍优雅降级返回 {} 并记 warning
    def raise_500(url: str, **kw):
        raise urllib.error.HTTPError(url, 500, "Server Error", {}, None)

    c3.get_json = raise_500  # type: ignore[method-assign]
    with patch.object(bili_client.logger, "warning") as mock_warn500:
        assert c3.get_pbp(1002) == {}
        assert mock_warn500.call_count == 1

    # 7.4 get_videoshot + VideoShot dataclass
    c4 = make_client()
    c4.get_json = lambda url, **kw: (
        {
            "code": 0,
            "data": {
                "image": ["//i0.hdslb.com/bfs/videoshot/1.jpg", "https://i0.hdslb.com/bfs/videoshot/2.jpg"],
                "index": [0, 5, 10, 15],
                "img_x_len": 10,
                "img_y_len": 10,
                "img_x_size": 160,
                "img_y_size": 90,
            },
        }
        if "/x/player/videoshot?bvid=BV1xx411c7m9&cid=1002&index=1" in url
        else {}
    )  # type: ignore[method-assign]
    shot = c4.get_videoshot("BV1xx411c7m9", 1002)
    assert isinstance(shot, VideoShot) and shot.ok
    assert shot.images == [
        "https://i0.hdslb.com/bfs/videoshot/1.jpg",
        "https://i0.hdslb.com/bfs/videoshot/2.jpg",
    ]
    assert shot.index == [0, 5, 10, 15]
    assert shot.img_x_size == 160 and shot.img_y_size == 90
    assert not VideoShot().ok

    # videoshot 无图或异常返回 None
    c4.get_json = lambda url, **kw: {"code": 0, "data": {"image": []}}  # type: ignore[method-assign]
    assert c4.get_videoshot("BV1xx411c7m9", 1002) is None
    c4.get_json = lambda url, **kw: (_ for _ in ()).throw(OSError("net err"))  # type: ignore[method-assign]
    assert c4.get_videoshot("BV1xx411c7m9", 1002) is None

    # 7.5 get_comments 与 get_stream_info 也自动调用 ensure_buvid
    c5 = make_client()
    c5.get_json = lambda url, **kw: {"code": 0, "data": {"replies": []}}  # type: ignore[method-assign]
    assert c5.get_comments(170001) == []

    c6 = make_client()
    c6.wbi_sign = lambda p: dict(p, w_rid="r", wts="1")  # type: ignore[method-assign]
    c6.get_json = lambda url, **kw: {"code": 0, "data": {"dash": {"video": [], "audio": []}}}  # type: ignore[method-assign]
    assert not c6.get_stream_info("BV1xx411c7m9", 1002).ok

    # 每个方法都触发了 ensure_buvid（meta=1, player_extras=1, subtitle_track=1, pbp=5, videoshot=3, comments=1, stream=1 => 13）
    assert buvid_count == 13, f"ensure_buvid 触发次数不符: {buvid_count}"
    print("  -> 原生信号与 ensure_buvid 自动触发测试通过！")


# =====================================================================
# 6. ASR 真实时间戳（ASRResult.segments & OpenAI verbose_json + 400/422 重试）
# =====================================================================


def test_asr_real_timestamps_and_fallback():
    print(">>> [测试 8] ASRResult.segments 与 OpenAI ASR verbose_json / 400 / 422 重试...")
    # ASRResult 向后兼容默认值
    default_res = ASRResult(text="hello")
    assert default_res.segments == []

    # 8.1 成功返回 verbose_json segments
    engine = OpenAICompatibleASREngine(api_key="sk-test", base_url="https://asr.example/v1", model="whisper-1")
    sent_bodies: list[bytes] = []

    def fake_urlopen_verbose(req, timeout=30):
        sent_bodies.append(req.data)
        return _FakeURLOpenResp({
            "text": "第一句 第二句",
            "duration": 12.5,
            "language": "zh",
            "segments": [
                {"id": 0, "start": 0.0, "end": 5.2, "text": " 第一句 "},
                {"id": 1, "start": 5.2, "end": 12.5, "text": "第二句"},
                {"id": 2, "start": 12.5, "end": 13.0, "text": "   "},  # 空段跳过
            ],
        })

    with patch.object(urllib.request, "urlopen", side_effect=fake_urlopen_verbose):
        res = engine.transcribe(b"FAKE_MP3", audio_format="mp3", language="zh")

    assert len(sent_bodies) == 1
    assert b'name="response_format"\r\n\r\nverbose_json\r\n' in sent_bodies[0]
    assert res.text == "第一句 第二句"
    assert res.duration_seconds == 12.5
    assert res.segments == [(0.0, 5.2, "第一句"), (5.2, 12.5, "第二句")]

    # 8.2 HTTP 400 和 422 均去掉 response_format 重试一次并成功
    for err_code in (400, 422):
        bodies_retry: list[bytes] = []

        def make_retry_side_effect(code: int):
            def _side_effect(req, timeout=30):
                bodies_retry.append(req.data)
                if len(bodies_retry) == 1:
                    raise urllib.error.HTTPError(
                        req.full_url, code, "Bad Request", {}, io.BytesIO(b'{"error":"unsupported response_format"}')
                    )
                return _FakeURLOpenResp({"text": "回退成功", "duration": 6.0})
            return _side_effect

        with patch.object(urllib.request, "urlopen", side_effect=make_retry_side_effect(err_code)):
            res_fb = engine.transcribe(b"FAKE_MP3", audio_format="mp3", language="auto")

        assert len(bodies_retry) == 2, f"HTTP {err_code} 应重试一次"
        assert b"verbose_json" in bodies_retry[0]
        assert b"response_format" not in bodies_retry[1]
        assert res_fb.text == "回退成功"
        assert res_fb.segments == []

    # 8.3 HTTP 401/500 不重试，直接报错
    bodies_401: list[bytes] = []

    def fake_401(req, timeout=30):
        bodies_401.append(req.data)
        raise urllib.error.HTTPError(req.full_url, 401, "Unauthorized", {}, io.BytesIO(b"invalid key"))

    with patch.object(urllib.request, "urlopen", side_effect=fake_401):
        failed = False
        try:
            engine.transcribe(b"FAKE_MP3")
        except RuntimeError as exc:
            failed = "401" in str(exc)
        assert failed and len(bodies_401) == 1

    # 8.4 MiMo 引擎兼容 ASRResult.segments 默认空列表
    mimo = MimoASREngine(api_key="mimo-test")
    with patch.object(
        urllib.request,
        "urlopen",
        return_value=_FakeURLOpenResp({
            "choices": [{"message": {"content": "小米转录测试"}}],
            "usage": {"seconds": 4.2},
        }),
    ):
        mres = mimo.transcribe(b"WAV", audio_format="wav", language="zh")
    assert mres.text == "小米转录测试"
    assert mres.duration_seconds == 4.2
    assert mres.segments == []
    print("  -> ASR 时间戳与重试测试通过！")


# =====================================================================
# 7. 代码规范校验：禁止导入内置 logging
# =====================================================================


def test_no_builtin_logging_import():
    print(">>> [测试 9] 检查所属模块未导入 Python 内置 logging...")
    files = [
        PROJECT_ROOT / "core/client/bili_client.py",
        PROJECT_ROOT / "core/client/up_extractor.py",
        PROJECT_ROOT / "core/client/card_extractor.py",
        PROJECT_ROOT / "core/auth/credential_manager.py",
        PROJECT_ROOT / "core/asr/base.py",
        PROJECT_ROOT / "core/asr/engine_openai_compatible.py",
        PROJECT_ROOT / "core/asr/engine_mimo.py",
        Path(__file__).resolve(),
    ]
    for path in files:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert alias.name != "logging" and not alias.name.startswith("logging."), f"{path} 导入了 logging"
            elif isinstance(node, ast.ImportFrom):
                mod = node.module or ""
                assert mod != "logging" and not mod.startswith("logging."), f"{path} 导入了 logging"
    print("  -> logging 导入检查通过！")


if __name__ == "__main__":
    test_up_extractor_wbi_urlencode()
    test_b23_resolve_and_redirects()
    test_card_extractor_preserves_page()
    test_credential_manager_and_extra_cookies()
    test_thread_safety_no_deadlock()
    test_check_cookie_refresh()
    test_native_signals_and_auto_buvid()
    test_asr_real_timestamps_and_fallback()
    test_no_builtin_logging_import()
    print("[PASS] All client/auth/ASR offline unit tests passed.")
