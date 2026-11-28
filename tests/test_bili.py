"""Partition 1 (`core/bili/*`) 全面离线单元测试。

覆盖：
1. `transport.py`: IPv4 301/302/303/307/308 多跳重定向、超限报错、gzip/deflate 解压（不误破坏二进制 pvdata）、
   HTTP 412/429 & JSON -352 指数退避+抖动重试、HTTP 404/400 绝不重试；
2. `tid_map.py`: `resolve_tname`（raw 优先 / tid / tid_v2 兜底）与 `macro_category` 全大类映射；
3. `pvdata` & `get_videoshot`: 二进制 `>H` 解包、前导双 0 哨兵剥离、空 index 自动拉取 pvdata、JSON index 双 0 归整；
4. `get_comments`: 评论附图 `CommentImage` 提取（`http://`/`//` -> `https://`）、rpid+文本去重（置顶不重复）、
   置顶保留 2400 字 vs 普通 1200 字、纯图评论保留；
5. `get_stream_info`: `frameRate` 解析（`60.000` / `30000/1001`）、`SHARP_1080P30`（1080P30 胜 1080P60/4K/HEVC/高码率）、
   `FAST_720P`（720P > 480P > 最低>720P > 360P）、`AUDIO_ONLY`（最佳音频+最轻视频）；
6. `get_pbp`: 2026 `r=loader` 协议解包、`get_video_meta` cid->(aid, bvid) 缓存复用、HTTP 404 静默 debug（零 warning）、500 优雅降级；
7. `get_video_meta` / `get_player_extras` / `get_danmaku` / `get_popular_feed` / `get_homepage_feed`；
8. `card.py`: 小程序卡片 JSON/XML/Reply/raw_message 提取并保留 `?p=N`；
9. `up.py`: `normalize_up_query`、`fetch_up_profile`（WBI urlencode）、`search_up_by_name`（含 `<em>` 清理与异常降级）；
10. `auth.py`: `CredentialManager`、`BiliQrLoginService`（crossDomain Set-Cookie 与 query 兜底、render_qr_png）、
    `WbiSigner` 并发线程安全无死锁、30s TTL 缓存、check_cookie_refresh；
11. 静态规范检查：`core/bili/*.py` 零 `import logging`（全部使用 `from astrbot.api import logger`）。
"""

from __future__ import annotations

import ast
import gzip
import http.cookiejar
import io
import json
import struct
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import zlib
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

import core.bili.api as bili_api
import core.bili.auth as bili_auth
import core.bili.transport as bili_transport
from core.bili import (
    AV_RE,
    B23_RE,
    BV_RE,
    PAGE_RE,
    BiliClient,
    BiliQrLoginService,
    BiliTransport,
    CredentialManager,
    PollResult,
    QrCodeSession,
    UpProfile,
    WbiSigner,
    extract_bilibili_card_url,
    extract_page_number,
    fetch_up_profile,
    macro_category,
    normalize_up_query,
    parse_pvdata_timestamps,
    render_qr_png,
    resolve_tname,
    search_up_by_name,
    with_page,
)
from core.models import CommentImage, RawVideoMeta, StreamInfo, StreamPurpose, VideoShot


# =====================================================================
# 辅助：离线 HTTP 连接与响应模拟器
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


def _make_fake_conn_factory(
    routes: dict[str, list[tuple[int, bytes, dict]] | tuple[int, bytes, dict]],
    seen_urls: list[str],
    seen_headers: list[dict] | None = None,
):
    """构造可拦截 _IPv4HTTPConnection / _IPv4HTTPSConnection 的假连接工厂（支持队列响应）。"""
    call_counts: dict[str, int] = {}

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
                spec = routes[self._url]
                if isinstance(spec, list):
                    idx = call_counts.get(self._url, 0)
                    call_counts[self._url] = idx + 1
                    status, body, hdrs = spec[min(idx, len(spec) - 1)]
                else:
                    status, body, hdrs = spec
                return _FakeHTTPResponse(status, body, hdrs)

            def close(self):
                pass

        return _FakeConn

    return factory("http"), factory("https")


# =====================================================================
# 1. transport.py: 重定向、解压、412/429/-352 退避重试、404/400 不重试
# =====================================================================


def test_transport_redirects_decompress_and_retries():
    print(">>> [测试 1] transport.py 重定向、解压与 412/429/-352/404/400 重试策略...")
    raw_deflate_xml = zlib.compress('<?xml version="1.0"?><i><d p="1.5,1,25">弹幕</d></i>'.encode("utf-8"))[2:-4]
    raw_pvdata = struct.pack(">4H", 0, 0, 10, 20)

    routes = {
        "https://b23.tv/r0": (302, b"", {"Location": "/r1"}),
        "https://b23.tv/r1": (301, b"", {"Location": "https://b23.tv/r2"}),
        "https://b23.tv/r2": (303, b"", {"Location": "https://b23.tv/r3"}),
        "https://b23.tv/r3": (307, b"", {"Location": "https://b23.tv/r4"}),
        "https://b23.tv/r4": (308, b"", {"Location": "https://b23.tv/r5"}),
        "https://b23.tv/r5": (200, gzip.compress(b'{"ok":true}'), {"Content-Encoding": "gzip"}),
        # 超过 5 跳
        "https://b23.tv/loop0": (302, b"", {"Location": "https://b23.tv/loop1"}),
        "https://b23.tv/loop1": (302, b"", {"Location": "https://b23.tv/loop2"}),
        "https://b23.tv/loop2": (302, b"", {"Location": "https://b23.tv/loop3"}),
        "https://b23.tv/loop3": (302, b"", {"Location": "https://b23.tv/loop4"}),
        "https://b23.tv/loop4": (302, b"", {"Location": "https://b23.tv/loop5"}),
        "https://b23.tv/loop5": (302, b"", {"Location": "https://b23.tv/loop6"}),
        # 解压：显式 deflate、裸 deflate XML、二进制 pvdata（不能破坏）
        "https://api.bilibili.com/deflate": (200, zlib.compress(b'{"d":1}'), {"Content-Encoding": "deflate"}),
        "https://api.bilibili.com/dm_raw": (200, raw_deflate_xml, {}),
        "https://i0.hdslb.com/pv.bin": (200, raw_pvdata, {}),
        # 重试测试
        "https://api.bilibili.com/retry412": [
            (412, b"", {}),
            (429, b"", {}),
            (200, b'{"code":0,"data":{"ok":1}}', {}),
        ],
        "https://api.bilibili.com/retry352": [
            (200, b'{"code":-352,"message":"risk"}', {}),
            (200, b'{"code":0,"data":{"ok":2}}', {}),
        ],
        "https://api.bilibili.com/err404": [
            (404, b"not found", {}),
            (200, b'{"code":0}', {}),
        ],
        "https://api.bilibili.com/err400": [
            (400, b"bad req", {}),
            (200, b'{"code":0}', {}),
        ],
    }
    seen: list[str] = []
    fake_http, fake_https = _make_fake_conn_factory(routes, seen)
    tr = BiliTransport(timeout=5, interval=0.0)

    sleeps: list[float] = []
    with patch.object(bili_transport, "_IPv4HTTPConnection", fake_http), patch.object(
        bili_transport, "_IPv4HTTPSConnection", fake_https
    ), patch.object(bili_transport.time, "sleep", side_effect=lambda s: sleeps.append(s)):
        # 5 跳成功，返回 (final_url, raw_bytes)
        final_url, raw = tr.resolve_redirect("https://b23.tv/r0")
        assert final_url == "https://b23.tv/r5"
        assert json.loads(raw.decode("utf-8")) == {"ok": True}

        # 6 跳超限抛出 302 HTTPError
        raised = False
        try:
            tr.request_raw("https://b23.tv/loop0")
        except urllib.error.HTTPError as exc:
            raised = True
            assert exc.code == 302
        assert raised

        # deflate / raw deflate / 二进制 pvdata
        assert json.loads(tr.request_raw("https://api.bilibili.com/deflate").decode("utf-8")) == {"d": 1}
        assert b"<d p=" in tr.request_raw("https://api.bilibili.com/dm_raw")
        assert tr.request_raw("https://i0.hdslb.com/pv.bin") == raw_pvdata

        # 412 -> 429 -> 200（退避两次，第 2 次基线大于第 1 次）
        sleeps.clear()
        res_412 = tr.get_json("https://api.bilibili.com/retry412", retries=2)
        assert res_412 == {"code": 0, "data": {"ok": 1}}
        assert len(sleeps) == 2
        assert sleeps[0] >= 1.2 and sleeps[1] >= 2.4

        # JSON -352 -> 0
        sleeps.clear()
        res_352 = tr.get_json("https://api.bilibili.com/retry352", retries=2)
        assert res_352 == {"code": 0, "data": {"ok": 2}}
        assert len(sleeps) == 1 and sleeps[0] >= 1.0

        # HTTP 404 绝不重试
        sleeps.clear()
        before_404 = seen.count("https://api.bilibili.com/err404")
        got_404 = False
        try:
            tr.get_json("https://api.bilibili.com/err404", retries=3)
        except urllib.error.HTTPError as exc:
            got_404 = exc.code == 404
        assert got_404
        assert seen.count("https://api.bilibili.com/err404") - before_404 == 1
        assert sleeps == []

        # HTTP 400 绝不重试
        before_400 = seen.count("https://api.bilibili.com/err400")
        got_400 = False
        try:
            tr.get_json("https://api.bilibili.com/err400", retries=3)
        except urllib.error.HTTPError as exc:
            got_400 = exc.code == 400
        assert got_400
        assert seen.count("https://api.bilibili.com/err400") - before_400 == 1
        assert sleeps == []

    print("  -> transport.py 测试通过！")


# =====================================================================
# 2. b23.tv 短链解析、AV_RE lookbehind 与 ?p=N 保留
# =====================================================================


def test_resolve_ref_b23_and_regex():
    print(">>> [测试 2] resolve_ref 短链提取、AV_RE 防误匹配与 ?p=N 保留...")
    assert extract_page_number("https://www.bilibili.com/video/BV1xx411c7m9?p=3") == 3
    assert with_page("BV1xx411c7m9", 1) == "BV1xx411c7m9"
    assert with_page("BV1xx411c7m9", 3) == "BV1xx411c7m9?p=3"
    assert AV_RE.search("nav123 fav456 wav16") is None
    assert AV_RE.search("https://www.bilibili.com/video/av170001").group(1) == "170001"

    routes = {
        "https://b23.tv/chatshort": (
            302,
            b"",
            {"Location": "https://www.bilibili.com/video/BV1xx411c7m9?p=3&vd_source=abc"},
        ),
        "http://b23.tv/multihop": (301, b"", {"Location": "https://b23.tv/hop2"}),
        "https://b23.tv/hop2": (307, b"", {"Location": "https://m.bilibili.com/video/av170001?p=4"}),
        "https://b23.tv/nopage": (308, b"", {"Location": "https://www.bilibili.com/video/BV1AB411c7mD"}),
        "https://b23.tv/html200": (
            200,
            b"<html>nav123 <a href='https://www.bilibili.com/video/BV199411c7mZ?p=5'>go</a></html>",
            {},
        ),
        "https://b23.tv/noavfp": (200, b"<html>nav123 fav456 wav16</html>", {}),
    }
    seen: list[str] = []
    fake_http, fake_https = _make_fake_conn_factory(routes, seen)

    client = BiliClient(interval=0.0)
    with patch.object(bili_transport, "_IPv4HTTPConnection", fake_http), patch.object(
        bili_transport, "_IPv4HTTPSConnection", fake_https
    ):
        assert client.resolve_ref("快看 https://b23.tv/chatshort 绝了") == "BV1xx411c7m9?p=3"
        assert seen[-1] == "https://b23.tv/chatshort"
        assert client.resolve_ref("看 http://b23.tv/multihop") == "av170001?p=4"
        assert client.resolve_ref("https://b23.tv/nopage?p=6") == "BV1AB411c7mD?p=6"
        assert client.resolve_ref("https://b23.tv/html200") == "BV199411c7mZ?p=5"
        assert client.resolve_ref("https://b23.tv/noavfp") == "https://b23.tv/noavfp"

    print("  -> resolve_ref 测试通过！")


# =====================================================================
# 3. tid_map.py: resolve_tname & macro_category
# =====================================================================


def test_tid_map():
    print(">>> [测试 3] tid_map.py 分区映射与宏观大类归类...")
    # raw_tname 非空优先
    assert resolve_tname(17, 2064, "自定义分区") == "自定义分区"
    # tid 映射覆盖所有核心分区
    assert resolve_tname(17) == "单机游戏"
    assert resolve_tname(171) == "电子竞技"
    assert resolve_tname(172) == "手机游戏"
    assert resolve_tname(65) == "网络游戏"
    assert resolve_tname(173) == "桌游棋牌"
    assert resolve_tname(121) == "GMV"
    assert resolve_tname(136) == "音游"
    assert resolve_tname(19) == "Mugen"
    assert resolve_tname(201) == "科学科普"
    assert resolve_tname(124) == "社科·法律·心理"
    assert resolve_tname(207) == "财经商业"
    assert resolve_tname(208) == "校园学习"
    assert resolve_tname(209) == "职业职场"
    assert resolve_tname(228) == "人文历史"
    assert resolve_tname(95) == "数码"
    assert resolve_tname(230) == "软件应用"
    assert resolve_tname(231) == "计算机技术"
    assert resolve_tname(232) == "科工机械"
    assert resolve_tname(233) == "极客DIY"
    assert resolve_tname(24) == "MAD·AMV"
    assert resolve_tname(25) == "MMD·3D"
    assert resolve_tname(47) == "短片·手书"
    assert resolve_tname(27) == "综合"
    assert resolve_tname(28) == "原创音乐"
    assert resolve_tname(31) == "翻唱"
    assert resolve_tname(29) == "现场"
    assert resolve_tname(30) == "VOCALOID·UTAU"
    assert resolve_tname(193) == "MV"
    assert resolve_tname(20) == "宅舞"
    assert resolve_tname(138) == "搞笑"
    assert resolve_tname(21) == "日常"
    assert resolve_tname(76) == "美食制作"
    assert resolve_tname(212) == "美食侦探"
    assert resolve_tname(254) == "亲子"
    assert resolve_tname(182) == "影视杂谈"
    assert resolve_tname(183) == "影视剪辑"
    assert resolve_tname(22) == "鬼畜调教"
    assert resolve_tname(26) == "音MAD"
    assert resolve_tname(202) == "资讯热点"
    assert resolve_tname(203) == "环球"
    assert resolve_tname(204) == "社会"
    assert resolve_tname(205) == "综合资讯"
    assert resolve_tname(157) == "美妆护肤"
    assert resolve_tname(158) == "穿搭"
    assert resolve_tname(176) == "汽车生活"
    assert resolve_tname(235) == "运动综合"
    assert resolve_tname(217) == "动物综合"

    # tid_v2 兜底
    assert resolve_tname(0, 2064) == "手机游戏"
    assert resolve_tname(0, 2079) == "单机游戏"
    assert resolve_tname(0, 2098) == "科技资讯"
    assert resolve_tname(0, 2103) == "数码科技"
    assert resolve_tname(99999, 99999) == ""

    # macro_category
    assert macro_category(172) == "game"
    assert macro_category(0, 2064) == "game"
    assert macro_category(0, 0, "电子竞技") == "game"
    assert macro_category(95) == "tech_science"
    assert macro_category(231) == "tech_science"
    assert macro_category(0, 2098) == "tech_science"
    assert macro_category(0, 2103) == "tech_science"
    assert macro_category(202) == "news_finance"
    assert macro_category(207) == "news_finance"
    assert macro_category(24) == "anime_music"
    assert macro_category(31) == "anime_music"
    assert macro_category(22) == "anime_music"
    assert macro_category(76) == "life"
    assert macro_category(182) == "life"
    assert macro_category(217) == "life"
    assert macro_category(99999, 0, "") == "other"
    # 所有已知 tid / tid_v2 按 ID 归类与按中文分区名归类必须完全一致且不落入 other
    from core.bili.tid_map import TID_MAP, TID_V2_MAP
    for tid_val, name in TID_MAP.items():
        cat_id = macro_category(tid_val)
        cat_name = macro_category(0, 0, name)
        assert cat_id != "other" and cat_id == cat_name, f"tid={tid_val} ({name}): id={cat_id} name={cat_name}"
    for tid_v2_val, name in TID_V2_MAP.items():
        cat_id = macro_category(0, tid_v2_val)
        cat_name = macro_category(0, 0, name)
        assert cat_id != "other" and cat_id == cat_name, f"tid_v2={tid_v2_val} ({name}): id={cat_id} name={cat_name}"
    print("  -> tid_map.py 测试通过！")


# =====================================================================
# 4. pvdata 二进制解包与 get_videoshot
# =====================================================================


def test_pvdata_and_videoshot():
    print(">>> [测试 4] parse_pvdata_timestamps 与 get_videoshot（pvdata 自动抓取 + 双 0 归整）...")
    # 重复前导 0 哨兵剥离
    raw_dup0 = struct.pack(">5H", 0, 0, 15, 30, 45)
    assert parse_pvdata_timestamps(raw_dup0) == [0, 15, 30, 45]
    # 无重复前导 0 保持原样
    raw_single0 = struct.pack(">4H", 0, 15, 30, 45)
    assert parse_pvdata_timestamps(raw_single0) == [0, 15, 30, 45]
    # 空/奇数长度安全处理
    assert parse_pvdata_timestamps(b"") == []
    assert parse_pvdata_timestamps(b"\x01") == []
    assert parse_pvdata_timestamps(struct.pack(">3H", 0, 0, 12) + b"\xff") == [0, 12]

    # 4.1 JSON index 为空 + 存在 pvdata -> 自动拉取 pvdata 并填充 index
    c = BiliClient(interval=0.0)
    c.ensure_buvid = lambda: None  # type: ignore[method-assign]
    pv_calls: list[str] = []

    c.get_json = lambda url, **kw: {
        "code": 0,
        "data": {
            "image": ["//i0.hdslb.com/bfs/videoshot/p1.jpg", "http://i0.hdslb.com/bfs/videoshot/p2.jpg"],
            "pvdata": "//i0.hdslb.com/bfs/videoshot/p1.bin",
            "index": [],
            "img_x_len": 10,
            "img_y_len": 10,
            "img_x_size": 160,
            "img_y_size": 90,
        },
    }  # type: ignore[method-assign]

    def fake_raw(url: str, headers=None) -> bytes:
        pv_calls.append(url)
        return struct.pack(">5H", 0, 0, 8, 16, 24)

    c.request_raw = fake_raw  # type: ignore[method-assign]
    shot = c.get_videoshot("BV1xx411c7m9", 1001)
    assert isinstance(shot, VideoShot) and shot.ok
    assert shot.images == [
        "https://i0.hdslb.com/bfs/videoshot/p1.jpg",
        "https://i0.hdslb.com/bfs/videoshot/p2.jpg",
    ]
    assert shot.pvdata_url == "https://i0.hdslb.com/bfs/videoshot/p1.bin"
    assert pv_calls == ["https://i0.hdslb.com/bfs/videoshot/p1.bin"]
    assert shot.index == [0, 8, 16, 24]

    # 4.2 JSON index 自带重复前导 [0, 0, ...] -> 同样归整为 [0, ...] 且不重复下载 pvdata
    pv_calls.clear()
    c.get_json = lambda url, **kw: {
        "code": 0,
        "data": {
            "image": ["https://i0.hdslb.com/bfs/videoshot/p1.jpg"],
            "pvdata": "http://i0.hdslb.com/bfs/videoshot/p1.bin",
            "index": [0, 0, 5, 10, 15],
            "img_x_len": 10,
            "img_y_len": 10,
            "img_x_size": 160,
            "img_y_size": 90,
        },
    }  # type: ignore[method-assign]
    shot2 = c.get_videoshot("BV1xx411c7m9", 1001)
    assert shot2 is not None
    assert shot2.index == [0, 5, 10, 15]
    assert shot2.pvdata_url == "https://i0.hdslb.com/bfs/videoshot/p1.bin"
    assert pv_calls == []
    print("  -> pvdata 与 get_videoshot 测试通过！")


# =====================================================================
# 5. get_comments: 附图提取、rpid/文本去重、置顶 2400 字 vs 普通 1200 字
# =====================================================================


def test_get_comments_pictures_and_dedup():
    print(">>> [测试 5] get_comments 评论附图提取、置顶 rpid 去重与字数上限...")
    c = BiliClient(interval=0.0)
    c.ensure_buvid = lambda: None  # type: ignore[method-assign]

    long_pinned_text = "配装轴：" + "A" * 2300  # 2304 chars (<= 2400, > 1200)
    long_normal_text = "普通评论：" + "B" * 1600  # 1605 chars -> 截断至 1200

    def fake_get_json(url: str, **kw):
        if "pn=1" in url and "sort=2" in url:
            return {
                "code": 0,
                "data": {
                    "top_replies": [
                        {
                            "rpid": 10001,
                            "like": 520,
                            "member": {"uname": "攻略UP主"},
                            "content": {
                                "message": long_pinned_text,
                                "pictures": [
                                    {
                                        "img_src": "http://i0.hdslb.com/bfs/new_dyn/build1.jpg",
                                        "img_width": 2372,
                                        "img_height": 1080,
                                    },
                                    {
                                        "img_src": "//i0.hdslb.com/bfs/new_dyn/build2.png",
                                        "img_width": 1920,
                                        "img_height": 1080,
                                    },
                                ],
                            },
                            "replies": [
                                {"content": {"message": "补充说明：带专武"}}
                            ],
                        }
                    ],
                    "replies": [
                        # 相同 rpid 的置顶评论再次出现在 replies 中 -> 必须去重！
                        {
                            "rpid": 10001,
                            "like": 520,
                            "member": {"uname": "攻略UP主"},
                            "content": {"message": long_pinned_text},
                        },
                        # 普通长评论 + 附图
                        {
                            "rpid": 10002,
                            "like": 88,
                            "member": {"uname": "热心课代表"},
                            "content": {
                                "message": long_normal_text,
                                "pictures": [
                                    {
                                        "img_src": "https://i0.hdslb.com/bfs/new_dyn/sheet.jpg",
                                        "img_width": 1200,
                                        "img_height": 800,
                                    }
                                ],
                            },
                        },
                        # 纯图无文字评论也应保留
                        {
                            "rpid": 10003,
                            "like": 30,
                            "member": {"uname": "截图党"},
                            "content": {
                                "message": "",
                                "pictures": [
                                    {
                                        "img_src": "http://i0.hdslb.com/bfs/new_dyn/only_pic.jpg",
                                        "img_width": 800,
                                        "img_height": 600,
                                    }
                                ],
                            },
                        },
                    ],
                },
            }
        return {"code": 0, "data": {"replies": []}}

    c.get_json = fake_get_json  # type: ignore[method-assign]
    comments = c.get_comments(170001, limit=40)
    assert len(comments) == 3, f"置顶重复应被去除，实际条数: {len(comments)}"

    pinned = comments[0]
    assert pinned.pinned is True
    assert pinned.uname == "攻略UP主"
    assert len(pinned.content) == len(long_pinned_text)  # > 1200 且完整保留到 2400 以内
    assert pinned.replies == ["补充说明：带专武"]
    assert len(pinned.pictures) == 2
    assert pinned.pictures[0] == CommentImage(
        url="https://i0.hdslb.com/bfs/new_dyn/build1.jpg",
        width=2372,
        height=1080,
        author="攻略UP主",
        pinned=True,
        like=520,
    )
    assert pinned.pictures[1].url == "https://i0.hdslb.com/bfs/new_dyn/build2.png"

    normal = comments[1]
    assert normal.pinned is False
    assert len(normal.content) == 1200
    assert len(normal.pictures) == 1
    assert normal.pictures[0].pinned is False
    assert normal.pictures[0].like == 88

    pic_only = comments[2]
    assert pic_only.content == ""
    assert len(pic_only.pictures) == 1
    assert pic_only.pictures[0].url == "https://i0.hdslb.com/bfs/new_dyn/only_pic.jpg"
    print("  -> get_comments 测试通过！")


# =====================================================================
# 6. get_stream_info: SHARP_1080P30 / FAST_720P / AUDIO_ONLY 选流排序
# =====================================================================


def test_get_stream_info_purposes():
    print(">>> [测试 6] get_stream_info SHARP_1080P30 / FAST_720P / AUDIO_ONLY 精准选流...")
    c = BiliClient(sessdata="s1", interval=0.0)
    c.ensure_buvid = lambda: None  # type: ignore[method-assign]
    c.wbi_sign = lambda p: dict(p, w_rid="r", wts="1")  # type: ignore[method-assign]

    full_dash = {
        "code": 0,
        "data": {
            "quality": 120,
            "dash": {
                "video": [
                    # 4K 30fps AVC
                    {
                        "id": 120,
                        "width": 3840,
                        "height": 2160,
                        "frameRate": "30.000",
                        "codecid": 7,
                        "bandwidth": 12_000_000,
                        "baseUrl": "https://cdn/4k30.m4s",
                    },
                    # 1080P 60fps AVC
                    {
                        "id": 116,
                        "width": 1920,
                        "height": 1080,
                        "frameRate": "60.000",
                        "codecid": 7,
                        "bandwidth": 4_500_000,
                        "baseUrl": "https://cdn/1080p60.m4s",
                    },
                    # 1080P+ 30fps AVC (高码率)
                    {
                        "id": 112,
                        "width": 1920,
                        "height": 1080,
                        "frameRate": "30000/1001",
                        "codecid": 7,
                        "bandwidth": 3_600_000,
                        "baseUrl": "https://cdn/1080p30_hi.m4s",
                    },
                    # 1080P 30fps HEVC (码率更低但非 AVC)
                    {
                        "id": 80,
                        "width": 1920,
                        "height": 1080,
                        "frameRate": "30000/1001",
                        "codecid": 12,
                        "bandwidth": 1_100_000,
                        "baseUrl": "https://cdn/1080p30_hevc.m4s",
                    },
                    # 1080P 30fps AVC (低码率 -> SHARP_1080P30 最优！)
                    {
                        "id": 80,
                        "width": 1920,
                        "height": 1080,
                        "frameRate": "30000/1001",
                        "codecid": 7,
                        "bandwidth": 1_800_000,
                        "baseUrl": "https://cdn/1080p30_avc.m4s",
                    },
                    # 720P 60fps AVC
                    {
                        "id": 74,
                        "width": 1280,
                        "height": 720,
                        "frameRate": "60.000",
                        "codecid": 7,
                        "bandwidth": 1_400_000,
                        "baseUrl": "https://cdn/720p60.m4s",
                    },
                    # 720P 30fps AVC -> FAST_720P 最优！
                    {
                        "id": 64,
                        "width": 1280,
                        "height": 720,
                        "frameRate": "30.000",
                        "codecid": 7,
                        "bandwidth": 900_000,
                        "baseUrl": "https://cdn/720p30_avc.m4s",
                    },
                    # 480P 30fps AVC
                    {
                        "id": 32,
                        "width": 852,
                        "height": 480,
                        "frameRate": "30.000",
                        "codecid": 7,
                        "bandwidth": 500_000,
                        "baseUrl": "https://cdn/480p30.m4s",
                    },
                    # 360P 30fps AVC -> AUDIO_ONLY 最轻兜底视频！
                    {
                        "id": 16,
                        "width": 640,
                        "height": 360,
                        "frameRate": "30.000",
                        "codecid": 7,
                        "bandwidth": 220_000,
                        "baseUrl": "https://cdn/360p30.m4s",
                    },
                ],
                "audio": [
                    {"id": 30216, "bandwidth": 64_000, "baseUrl": "https://cdn/a64.m4s"},
                    {"id": 30280, "bandwidth": 192_000, "baseUrl": "https://cdn/a192.m4s"},
                ],
            },
        },
    }
    c.get_json = lambda url, **kw: full_dash  # type: ignore[method-assign]

    # 6.1 SHARP_1080P30 -> 选 1080P30 AVC 低码率（击败 4K、1080P60、1080P+、HEVC）
    s_sharp = c.get_stream_info("BV1xx411c7m9", 1001, StreamPurpose.SHARP_1080P30)
    assert isinstance(s_sharp, StreamInfo) and s_sharp.ok
    assert s_sharp.video_url == "https://cdn/1080p30_avc.m4s"
    assert s_sharp.audio_url == "https://cdn/a192.m4s"
    assert s_sharp.height == 1080 and s_sharp.width == 1920
    assert abs(s_sharp.fps - 29.97) < 0.05
    assert s_sharp.quality == 80 and s_sharp.codecid == 7 and s_sharp.bandwidth == 1_800_000

    # 6.2 FAST_720P -> 选 720P30 AVC
    s_fast = c.get_stream_info("BV1xx411c7m9", 1001, StreamPurpose.FAST_720P)
    assert s_fast.video_url == "https://cdn/720p30_avc.m4s"
    assert s_fast.height == 720 and s_fast.fps == 30.0 and s_fast.quality == 64

    # 6.3 FAST_720P 退化顺序：无 720P 时 480P > 1080P；无 480~720 时 1080P > 4K > 360P
    no_720 = {
        "code": 0,
        "data": {
            "dash": {
                "video": [
                    {"id": 80, "height": 1080, "width": 1920, "frameRate": "30", "codecid": 7, "bandwidth": 1_800_000, "baseUrl": "https://cdn/1080.m4s"},
                    {"id": 32, "height": 480, "width": 852, "frameRate": "30", "codecid": 7, "bandwidth": 500_000, "baseUrl": "https://cdn/480.m4s"},
                    {"id": 16, "height": 360, "width": 640, "frameRate": "30", "codecid": 7, "bandwidth": 220_000, "baseUrl": "https://cdn/360.m4s"},
                ],
                "audio": [],
            }
        },
    }
    c.get_json = lambda url, **kw: no_720  # type: ignore[method-assign]
    assert c.get_stream_info("BV1xx411c7m9", 1001, StreamPurpose.FAST_720P).video_url == "https://cdn/480.m4s"

    no_480_720 = {
        "code": 0,
        "data": {
            "dash": {
                "video": [
                    {"id": 120, "height": 2160, "width": 3840, "frameRate": "30", "codecid": 7, "bandwidth": 10_000_000, "baseUrl": "https://cdn/4k.m4s"},
                    {"id": 80, "height": 1080, "width": 1920, "frameRate": "30", "codecid": 7, "bandwidth": 1_800_000, "baseUrl": "https://cdn/1080.m4s"},
                    {"id": 16, "height": 360, "width": 640, "frameRate": "30", "codecid": 7, "bandwidth": 220_000, "baseUrl": "https://cdn/360.m4s"},
                ],
                "audio": [],
            }
        },
    }
    c.get_json = lambda url, **kw: no_480_720  # type: ignore[method-assign]
    assert c.get_stream_info("BV1xx411c7m9", 1001, StreamPurpose.FAST_720P).video_url == "https://cdn/1080.m4s"

    # 6.4 AUDIO_ONLY -> 最佳音频 + 最轻视频
    c.get_json = lambda url, **kw: full_dash  # type: ignore[method-assign]
    s_audio = c.get_stream_info("BV1xx411c7m9", 1001, StreamPurpose.AUDIO_ONLY)
    assert s_audio.audio_url == "https://cdn/a192.m4s"
    assert s_audio.video_url == "https://cdn/360p30.m4s"

    # 6.5 竖屏视频（portrait: 1080x1920 / 720x1280 / 480x854 / 360x640）按短边档位精准选流
    portrait_dash = {
        "code": 0,
        "data": {
            "quality": 116,
            "dash": {
                "video": [
                    {"id": 120, "width": 2160, "height": 3840, "frameRate": "30.000", "codecid": 7, "bandwidth": 11_000_000, "baseUrl": "https://cdn/p_4k30.m4s"},
                    {"id": 116, "width": 1080, "height": 1920, "frameRate": "60.000", "codecid": 7, "bandwidth": 4_200_000, "baseUrl": "https://cdn/p_1080p60.m4s"},
                    {"id": 80, "width": 1080, "height": 1920, "frameRate": "30.000", "codecid": 7, "bandwidth": 1_700_000, "baseUrl": "https://cdn/p_1080p30.m4s"},
                    {"id": 64, "width": 720, "height": 1280, "frameRate": "30.000", "codecid": 7, "bandwidth": 880_000, "baseUrl": "https://cdn/p_720p30.m4s"},
                    {"id": 32, "width": 480, "height": 854, "frameRate": "30.000", "codecid": 7, "bandwidth": 460_000, "baseUrl": "https://cdn/p_480p30.m4s"},
                    {"id": 16, "width": 360, "height": 640, "frameRate": "30.000", "codecid": 7, "bandwidth": 210_000, "baseUrl": "https://cdn/p_360p30.m4s"},
                ],
                "audio": [
                    {"id": 30280, "bandwidth": 192_000, "baseUrl": "https://cdn/p_a192.m4s"},
                ],
            },
        },
    }
    c.get_json = lambda url, **kw: portrait_dash  # type: ignore[method-assign]
    ps_sharp = c.get_stream_info("BV1xx411c7m9", 1001, StreamPurpose.SHARP_1080P30)
    assert ps_sharp.video_url == "https://cdn/p_1080p30.m4s"
    assert ps_sharp.width == 1080 and ps_sharp.height == 1920 and ps_sharp.quality == 80
    ps_fast = c.get_stream_info("BV1xx411c7m9", 1001, StreamPurpose.FAST_720P)
    assert ps_fast.video_url == "https://cdn/p_720p30.m4s"
    assert ps_fast.width == 720 and ps_fast.height == 1280 and ps_fast.quality == 64
    ps_audio = c.get_stream_info("BV1xx411c7m9", 1001, StreamPurpose.AUDIO_ONLY)
    assert ps_audio.video_url == "https://cdn/p_360p30.m4s" and ps_audio.audio_url == "https://cdn/p_a192.m4s"
    print("  -> get_stream_info 测试通过！")


# =====================================================================
# 7. PBP 2026 loader + 404 静默 + get_video_meta + player_extras + feeds
# =====================================================================


def test_meta_pbp_player_extras_and_feeds():
    print(">>> [测试 7] get_video_meta、get_pbp 2026 loader/404静默、player_extras 与 feeds...")
    c = BiliClient(interval=0.0)
    c.ensure_buvid = lambda: None  # type: ignore[method-assign]
    c.wbi_sign = lambda p: dict(p, w_rid="r", wts="1")  # type: ignore[method-assign]

    # 7.1 get_video_meta: tid/tid_v2 兜底 tname + cover_url + pages + cid 缓存
    def fake_meta_json(url: str, **kw):
        if "/web-interface/view" in url:
            return {
                "code": 0,
                "data": {
                    "bvid": "BV14KWC6hE9y",
                    "aid": 90001,
                    "cid": 5001,
                    "title": "总力战一刀攻略",
                    "desc": "简介内容",
                    "pic": "http://i0.hdslb.com/bfs/archive/c.jpg",
                    "owner": {"name": "轴佬", "mid": 77},
                    "duration": 240,
                    "pubdate": 1710000000,
                    "tid": 0,
                    "tid_v2": 2064,
                    "tname": "",
                    "stat": {"view": 9999, "danmaku": 120, "reply": 50, "like": 800, "coin": 100, "favorite": 200, "share": 30},
                    "pages": [
                        {"cid": 5001, "part": "P1 演示", "duration": 100},
                        {"cid": 5002, "part": "P2 复盘", "duration": 140},
                    ],
                },
            }
        if "/tag/archive/tags" in url:
            return {"code": 0, "data": [{"tag_name": "蔚蓝档案"}, {"tag_name": "总力战"}]}
        return {}

    c.get_json = fake_meta_json  # type: ignore[method-assign]
    meta = c.get_video_meta("BV14KWC6hE9y?p=2")
    assert isinstance(meta, RawVideoMeta)
    assert meta.page == 2 and meta.cid == 5002 and meta.duration == 140
    assert meta.tid == 0 and meta.tid_v2 == 2064 and meta.tname == "手机游戏"
    assert meta.cover_url == "https://i0.hdslb.com/bfs/archive/c.jpg"
    assert meta.tags == ["蔚蓝档案", "总力战"]
    assert len(meta.pages) == 2 and meta.pages[1]["part"] == "P2 复盘"

    # 7.2 get_pbp 自动复用 get_video_meta 缓存的 (aid, bvid) 走 r=loader
    pbp_urls: list[str] = []

    def fake_pbp(url: str, **kw):
        pbp_urls.append(url)
        return {
            "modules": [
                {"name": "pbp", "load_mode": "pbp", "params": {"data": {"step_sec": 5, "events": {"default": [1.0, 9.5]}}}}
            ]
        }

    c.get_json = fake_pbp  # type: ignore[method-assign]
    pbp = c.get_pbp(5002)
    assert pbp == {"step_sec": 5, "events": {"default": [1.0, 9.5]}}
    qs = urllib.parse.parse_qs(urllib.parse.urlsplit(pbp_urls[-1]).query)
    assert qs["aid"] == ["90001"] and qs["cid"] == ["5002"] and qs["bvid"] == ["BV14KWC6hE9y"] and qs["r"] == ["loader"]

    # 7.3 PBP HTTP 404 静默（仅 debug，零 warning），500 记 warning
    def raise_404(url: str, **kw):
        raise urllib.error.HTTPError(url, 404, "Not Found", {}, None)

    c.get_json = raise_404  # type: ignore[method-assign]
    with patch.object(bili_api.logger, "warning") as m_warn, patch.object(bili_api.logger, "debug") as m_debug:
        assert c.get_pbp(5002) == {}
        assert m_warn.call_count == 0
        assert m_debug.call_count == 1

    def raise_500(url: str, **kw):
        raise urllib.error.HTTPError(url, 500, "Server Error", {}, None)

    c.get_json = raise_500  # type: ignore[method-assign]
    with patch.object(bili_api.logger, "warning") as m_warn500:
        assert c.get_pbp(5002) == {}
        assert m_warn500.call_count == 1

    # 7.4 get_player_extras: wbi/v2 -> player/v2 双接口兜底 + view_points
    def fake_player(url: str, **kw):
        if "/x/player/wbi/v2" in url:
            return {
                "code": 0,
                "data": {
                    "subtitle": {"subtitles": []},
                    "view_points": [{"from": 0, "to": 20, "content": "开场", "imgUrl": "//i0.hdslb.com/v1.jpg"}],
                },
            }
        if "/x/player/v2" in url:
            return {
                "code": 0,
                "data": {
                    "subtitle": {
                        "subtitles": [
                            {"lan": "ai-zh", "lan_doc": "中文（自动生成）", "type": 1, "subtitle_url": "//aisub/s.json"}
                        ]
                    }
                },
            }
        if "aisub/s.json" in url:
            return {"body": [{"from": 0.5, "to": 2.5, "content": "测试字幕"}]}
        return {}

    c.get_json = fake_player  # type: ignore[method-assign]
    track, vps = c.get_player_extras("BV14KWC6hE9y", 5002)
    assert track.ok and track.is_ai and track.items[0].content == "测试字幕"
    assert vps == [{"from": 0.0, "to": 20.0, "content": "开场", "img_url": "https://i0.hdslb.com/v1.jpg"}]

    # 7.5 get_danmaku HTML 反转义
    c.request_raw = lambda url, headers=None: b'<i><d p="12.5,1,25">233 &amp; 666</d></i>'  # type: ignore[method-assign]
    dms = c.get_danmaku(5002)
    assert len(dms) == 1 and dms[0].time_point == 12.5 and dms[0].text == "233 & 666"

    # 7.6 get_popular_feed & get_homepage_feed
    def fake_feeds(url: str, **kw):
        if "/web-interface/popular" in url:
            return {
                "code": 0,
                "data": {
                    "list": [
                        {
                            "bvid": "BV1pop0000001",
                            "aid": 1,
                            "cid": 11,
                            "title": "热门视频1",
                            "owner": {"name": "UP1", "mid": 101},
                            "duration": 180,
                            "tid": 95,
                            "stat": {"view": 50000},
                            "pic": "http://i0.hdslb.com/p1.jpg",
                        }
                    ]
                },
            }
        if "/index/top/feed/rcmd" in url:
            return {
                "code": 0,
                "data": {
                    "item": [
                        {"goto": "ad", "bvid": "BV1ad00000001", "title": "广告跳过"},
                        {
                            "goto": "av",
                            "bvid": "BV1rcmd000001",
                            "id": 2,
                            "cid": 22,
                            "title": "推荐视频1",
                            "owner": {"name": "UP2", "mid": 202},
                            "duration": 300,
                            "tid": 0,
                            "tid_v2": 2098,
                            "stat": {"view": 88888},
                            "pic": "//i0.hdslb.com/r1.jpg",
                        },
                    ]
                },
            }
        return {}

    c.get_json = fake_feeds  # type: ignore[method-assign]
    pop = c.get_popular_feed(limit=5)
    assert len(pop) == 1 and pop[0]["bvid"] == "BV1pop0000001" and pop[0]["tname"] == "数码"
    assert pop[0]["cover_url"] == "https://i0.hdslb.com/p1.jpg"

    home = c.get_homepage_feed(limit=5)
    assert len(home) == 1 and home[0]["bvid"] == "BV1rcmd000001" and home[0]["tname"] == "科技资讯"
    assert home[0]["cover_url"] == "https://i0.hdslb.com/r1.jpg"
    print("  -> meta/pbp/player_extras/feeds 测试通过！")


# =====================================================================
# 8. card.py: 小程序卡片、Reply 与 raw_message 保留 ?p=N
# =====================================================================


def test_card_extractor():
    print(">>> [测试 8] card.py 卡片/引用/raw_message 提取与 ?p=N 保留...")
    ev_json = SimpleNamespace(
        message_obj=SimpleNamespace(
            message=[
                SimpleNamespace(
                    data={"meta": {"detail_1": {"qqdocurl": "https://www.bilibili.com/video/BV1xx411c7m9?p=3&vd_source=1"}}}
                )
            ]
        ),
        raw_message=None,
    )
    assert extract_bilibili_card_url(ev_json) == "BV1xx411c7m9?p=3"

    ev_b23 = SimpleNamespace(
        message_obj=SimpleNamespace(
            message=[
                SimpleNamespace(
                    data=json.dumps({"meta": {"news": {"jumpUrl": "https://b23.tv/abc1234?p=2&share=1"}}})
                )
            ]
        ),
        raw_message=None,
    )
    assert extract_bilibili_card_url(ev_b23) == "https://b23.tv/abc1234?p=2"

    ev_reply = SimpleNamespace(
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
    assert extract_bilibili_card_url(ev_reply) == "BV1AB411c7mD?p=4"

    ev_raw = SimpleNamespace(
        message_obj=SimpleNamespace(message=[]),
        raw_message=(
            '{"icon":"https:\\/\\/www.bilibili.com\\/favicon.ico?p=9",'
            '"qqdocurl":"https:\\/\\/www.bilibili.com\\/video\\/BV1CD411c7mE?p=5"}'
        ),
    )
    assert extract_bilibili_card_url(ev_raw) == "BV1CD411c7mE?p=5"

    ev_p1 = SimpleNamespace(
        message_obj=SimpleNamespace(message=[]),
        raw_message={"jumpUrl": "https://www.bilibili.com/video/BV1xx411c7m9?p=1"},
    )
    assert extract_bilibili_card_url(ev_p1) == "BV1xx411c7m9"
    print("  -> card.py 测试通过！")


# =====================================================================
# 9. up.py: normalize_up_query, fetch_up_profile, search_up_by_name
# =====================================================================


def test_up_extractor_and_search():
    print(">>> [测试 9] up.py fetch_up_profile（WBI urlencode）与 search_up_by_name...")
    assert normalize_up_query("uid:123456") == "123456"
    assert normalize_up_query("https://space.bilibili.com/987654/video") == "987654"
    assert normalize_up_query("影视飓风") == "影视飓风"

    captured: list[str] = []
    client = BiliClient(interval=0.0)

    def fake_get_json(url: str, headers=None, retries=2):
        captured.append(url)
        if "/finger/spi" in url:
            return {"code": 0, "data": {"b_3": "b3", "b_4": "b4"}}
        if "/web-interface/card" in url:
            return {
                "code": 0,
                "data": {
                    "card": {
                        "name": "影视飓风",
                        "sign": "无限进步",
                        "level_info": {"current_level": 6},
                        "fans": 10_000_000,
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
                    "list": {"vlist": [{"title": "画质测试第1期"}, {"title": "画质测试第2期"}]},
                    "page": {"count": 420},
                },
            }
        if "/x/web-interface/wbi/search/type" in url:
            return {
                "code": 0,
                "data": {
                    "result": [
                        {
                            "mid": 946974,
                            "uname": '<em class="keyword">影视</em>飓风',
                            "usign": "无限进步",
                            "fans": 10_000_000,
                            "videos": 420,
                            "level": 6,
                            "official_verify": {"desc": "bilibili 知名科技UP主"},
                            "upic": "//i0.hdslb.com/bfs/face/ysjf.jpg",
                        },
                        {
                            "mid": 0,
                            "uname": "无效条目",
                        },
                    ]
                },
            }
        raise AssertionError(f"未预期 URL: {url}")

    client.get_json = fake_get_json  # type: ignore[method-assign]
    profile = fetch_up_profile(client, 946974)
    assert isinstance(profile, UpProfile)
    assert profile.name == "影视飓风" and profile.level == 6 and profile.archive_count == 420
    assert profile.recent_archives == ["画质测试第1期", "画质测试第2期"]

    arc_url = [u for u in captured if "/x/space/wbi/arc/search" in u][0]
    assert "{" not in arc_url and "'" not in arc_url
    qs = urllib.parse.parse_qs(urllib.parse.urlsplit(arc_url).query)
    assert qs["mid"] == ["946974"] and "w_rid" in qs and "wts" in qs

    # search_up_by_name 正常检索 + HTML 高亮标签剥离
    users = search_up_by_name(client, "影视飓风", limit=5)
    assert len(users) == 1
    assert users[0]["uid"] == 946974
    assert users[0]["name"] == "影视飓风"
    assert users[0]["fans"] == 10_000_000
    assert users[0]["official_verify"] == "bilibili 知名科技UP主"
    assert users[0]["face"] == "https://i0.hdslb.com/bfs/face/ysjf.jpg"

    search_url = [u for u in captured if "/wbi/search/type" in u][0]
    qs_s = urllib.parse.parse_qs(urllib.parse.urlsplit(search_url).query)
    assert qs_s["search_type"] == ["bili_user"] and qs_s["keyword"] == ["影视飓风"]

    # 空关键字与异常时优雅降级返回 []
    assert search_up_by_name(client, "   ") == []
    client.get_json = lambda *a, **kw: (_ for _ in ()).throw(OSError("network down"))  # type: ignore[method-assign]
    assert search_up_by_name(client, "影视飓风") == []
    print("  -> up.py 测试通过！")


# =====================================================================
# 10. auth.py: CredentialManager, BiliQrLoginService, WbiSigner 并发与 TTL
# =====================================================================


def test_auth_module():
    print(">>> [测试 10] auth.py CredentialManager、BiliQrLoginService 与 WbiSigner 线程安全...")
    # 10.1 CredentialManager
    with tempfile.TemporaryDirectory() as tmp:
        cm = CredentialManager(Path(tmp))
        assert not cm.has_valid_credential()
        assert cm.as_cookie_dict() == {}

        cm.save({
            "sessdata": "  sess_v2  ",
            "bili_jct": "jct_v2",
            "dedeuserid": "424242",
            "refresh_token": "ref_v2",
        })
        cm2 = CredentialManager(Path(tmp))
        assert cm2.has_valid_credential()
        assert cm2.get_sessdata() == "sess_v2"
        assert cm2.get_bili_jct() == "jct_v2"
        assert cm2.get_dedeuserid() == "424242"
        assert cm2.get_refresh_token() == "ref_v2"
        assert cm2.as_cookie_dict() == {
            "SESSDATA": "sess_v2",
            "bili_jct": "jct_v2",
            "DedeUserID": "424242",
        }

        # BiliClient extra_cookies 与 media_headers
        c_full = BiliClient(sessdata="override_s", extra_cookies=cm2.as_cookie_dict())
        hdr_cookie = c_full.media_headers()["Cookie"]
        assert "SESSDATA=override_s" in hdr_cookie
        assert "bili_jct=jct_v2" in hdr_cookie
        assert "DedeUserID=424242" in hdr_cookie
        assert hdr_cookie.count("SESSDATA=") == 1

        cm2.clear()
        assert not cm2.has_valid_credential()

        # render_qr_png: 模拟 qrcode 模块与缺失回退
        class _FakeQrImg:
            def save(self, path):
                Path(path).write_bytes(b"\x89PNGFAKE")

        fake_qrcode = SimpleNamespace(make=lambda data: _FakeQrImg())
        with patch.dict(sys.modules, {"qrcode": fake_qrcode}):
            qr_path = render_qr_png("https://passport.bilibili.com/h5-app/passport/login/scan?key=abc", Path(tmp))
            assert qr_path is not None and qr_path.exists()

        with patch.dict(sys.modules, {"qrcode": None}):
            assert render_qr_png("https://passport.bilibili.com/scan", Path(tmp)) is None

    # 10.2 BiliQrLoginService: request_qrcode + poll_status (crossDomain Set-Cookie & query 回退)
    qr_svc = BiliQrLoginService(timeout=5)
    qr_svc._get_json = lambda url: (
        {
            "code": 0,
            "data": {
                "url": "https://passport.bilibili.com/h5-app/passport/login/scan?qrcode_key=K123",
                "qrcode_key": "K123",
            },
        }
        if "qrcode/generate" in url
        else {
            "code": 0,
            "data": {
                "code": 0,
                "message": "",
                "url": "https://passport.biligame.com/x/passport-login/web/crossDomain?SESSDATA=qs_s&bili_jct=qs_j&DedeUserID=999",
                "refresh_token": "rt_abc",
            },
        }
    )  # type: ignore[method-assign]

    sess = qr_svc.request_qrcode()
    assert isinstance(sess, QrCodeSession) and sess.qrcode_key == "K123" and sess.qr_image_path is None

    # 模拟 crossDomain 返回 Set-Cookie 写入 CookieJar
    def fake_build_opener(*handlers):
        jar = None
        for h in handlers:
            if isinstance(h, urllib.request.HTTPCookieProcessor):
                jar = h.cookiejar

        class _FakeOpener:
            def open(self, req, timeout=15):
                if jar is not None:
                    for name, val in (("SESSDATA", "cookie_sess"), ("bili_jct", "cookie_jct"), ("DedeUserID", "777")):
                        jar.set_cookie(
                            http.cookiejar.Cookie(
                                version=0,
                                name=name,
                                value=val,
                                port=None,
                                port_specified=False,
                                domain=".bilibili.com",
                                domain_specified=True,
                                domain_initial_dot=True,
                                path="/",
                                path_specified=True,
                                secure=True,
                                expires=None,
                                discard=True,
                                comment=None,
                                comment_url=None,
                                rest={},
                            )
                        )
                return io.BytesIO(b"")

        return _FakeOpener()

    with patch.object(bili_auth.urllib.request, "build_opener", side_effect=fake_build_opener):
        poll = qr_svc.poll_status("K123")
        assert isinstance(poll, PollResult) and poll.code == 0
        assert poll.credentials == {
            "sessdata": "cookie_sess",
            "bili_jct": "cookie_jct",
            "dedeuserid": "777",
            "refresh_token": "rt_abc",
        }

    # crossDomain 失败时自动回退到 URL query 参数
    with patch.object(bili_auth.urllib.request, "build_opener", side_effect=OSError("cd fail")):
        poll_fb = qr_svc.poll_status("K123")
        assert poll_fb.code == 0
        assert poll_fb.credentials == {
            "sessdata": "qs_s",
            "bili_jct": "qs_j",
            "dedeuserid": "999",
            "refresh_token": "rt_abc",
        }

    # 10.3 WbiSigner 并发线程安全 + check_cookie_refresh
    spi_calls = 0
    nav_calls = 0
    cnt_lock = threading.Lock()
    client = BiliClient(sessdata="s1", interval=0.01)

    def fake_request_raw(url: str, headers=None) -> bytes:
        nonlocal spi_calls, nav_calls
        client.transport._throttle()
        _ = client.transport.get_headers()
        time.sleep(0.015)
        if "/finger/spi" in url:
            with cnt_lock:
                spi_calls += 1
            return json.dumps({"code": 0, "data": {"b_3": "B3V2", "b_4": "B4V2"}}).encode()
        if "/web-interface/nav" in url:
            with cnt_lock:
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

    def worker(i: int):
        client.ensure_buvid()
        keys = client.wbi_keys()
        signed = client.wbi_sign({"bvid": f"BV1xx411c7m{i}", "note": "a!b'c(d)*"})
        assert "!" not in signed["note"] and "'" not in signed["note"] and "*" not in signed["note"]
        return keys, signed

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(worker, range(8)))

    assert len(results) == 8
    assert spi_calls == 1, f"并发 ensure_buvid 应只调用 1 次，实际 {spi_calls}"
    assert nav_calls == 1, f"并发 wbi_keys 应只调用 1 次，实际 {nav_calls}"
    cookie_hdr = client.transport.get_cookie_header()
    assert "buvid3=B3V2" in cookie_hdr and "buvid4=B4V2" in cookie_hdr and "SESSDATA=s1" in cookie_hdr

    # check_cookie_refresh
    client.get_json = lambda url, **kw: {"code": 0, "data": {"refresh": True, "timestamp": 1730000000000}}  # type: ignore[method-assign]
    assert client.check_cookie_refresh() == {"ok": True, "refresh": True, "timestamp": 1730000000000}
    client.get_json = lambda url, **kw: {"code": -101, "message": "未登录"}  # type: ignore[method-assign]
    assert client.check_cookie_refresh() == {"ok": False, "refresh": False, "timestamp": 0}
    client.get_json = lambda url, **kw: (_ for _ in ()).throw(OSError("timeout"))  # type: ignore[method-assign]
    assert client.check_cookie_refresh() == {"ok": False, "refresh": False, "timestamp": 0}
    print("  -> auth.py 测试通过！")


# =====================================================================
# 11. 静态检查：core/bili/*.py 严禁导入内置 logging
# =====================================================================


def test_no_stdlib_logging_import():
    print(">>> [测试 11] 检查 core/bili/*.py 零内置 logging 导入...")
    bili_dir = PROJECT_ROOT / "core" / "bili"
    py_files = sorted(bili_dir.glob("*.py"))
    assert len(py_files) == 7, f"预期 7 个文件，实际 {len(py_files)}: {[p.name for p in py_files]}"
    for py_file in py_files:
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert alias.name != "logging" and not alias.name.startswith("logging."), (
                        f"{py_file.name} 违规导入 logging"
                    )
            elif isinstance(node, ast.ImportFrom):
                mod = node.module or ""
                assert mod != "logging" and not mod.startswith("logging."), (
                    f"{py_file.name} 违规 from logging 导入"
                )
    print(f"  -> {len(py_files)} 个模块均符合 astrbot.api.logger 规范！")


def run_all() -> None:
    test_transport_redirects_decompress_and_retries()
    test_resolve_ref_b23_and_regex()
    test_tid_map()
    test_pvdata_and_videoshot()
    test_get_comments_pictures_and_dedup()
    test_get_stream_info_purposes()
    test_meta_pbp_player_extras_and_feeds()
    test_card_extractor()
    test_up_extractor_and_search()
    test_auth_module()
    test_no_stdlib_logging_import()
    print("[PASS] All v2 core/bili unit tests passed successfully!")


if __name__ == "__main__":
    run_all()
