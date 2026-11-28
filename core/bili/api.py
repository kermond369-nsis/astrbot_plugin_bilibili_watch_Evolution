"""B 站高阶数据采集客户端（BiliClient）。

基于 `BiliTransport` + `WbiSigner` 构建，提供：
1. 短链（b23.tv）与 BV/av 分 P 解析；
2. 视频元数据（含 tid/tid_v2 分区兜底、cover_url、pages 与 cid->aid 缓存）；
3. 字幕与官方分段看点（wbi/v2 -> player/v2 双接口兜底）；
4. 弹幕、评论（含评论附图 CommentImage 提取、rpid+文本去重、置顶长文本 2400 字保留）；
5. 2026 PBP 高能进度条（r=loader 协议解包 + 404 静默 debug）；
6. videoshot 雪碧图索引（支持自动下载并解包二进制 pvdata 时间戳与重复前导 0 归整）；
7. 面向内容场景的 DASH 取流选档（SHARP_1080P30 / FAST_720P / AUDIO_ONLY）；
8. 热门榜与首页推荐流抓取（用于发现与线上回归测试）。
"""

from __future__ import annotations

import html
import re
import struct
import threading
import urllib.error
import urllib.parse
from typing import Any

from astrbot.api import logger

from core.bili.auth import WbiSigner
from core.bili.tid_map import resolve_tname
from core.bili.transport import UA, BiliTransport
from core.models import (
    CommentImage,
    RawComment,
    RawDanmakuItem,
    RawSubtitleItem,
    RawVideoMeta,
    StreamInfo,
    StreamPurpose,
    SubtitleTrack,
    VideoShot,
)

BV_RE = re.compile(r"BV[0-9A-Za-z]{10}")
AV_RE = re.compile(r"(?<![0-9A-Za-z_])av(\d+)", re.IGNORECASE)
B23_RE = re.compile(r"https?://b23\.tv/[0-9A-Za-z]+")
PAGE_RE = re.compile(r"(?:[?&]|&amp;)(?:p|page)=(\d+)", re.IGNORECASE)


def extract_page_number(text: str) -> int:
    """从链接或重定向 HTML 中提取 1-based 分 P 序号；未指定时返回 0。"""
    match = PAGE_RE.search(text or "")
    if not match:
        return 0
    try:
        return max(1, int(match.group(1)))
    except ValueError:
        return 0


def with_page(video_id: str, page: int) -> str:
    """当分 P > 1 时拼接 `?p=N`，否则原样返回。"""
    return f"{video_id}?p={page}" if page and page > 1 else video_id


def _normalize_https_url(url: str) -> str:
    """将 // 或 http:// 开头的多媒体资源地址规范化为 https://。"""
    u = str(url or "").strip()
    if not u:
        return ""
    if u.startswith("//"):
        return "https:" + u
    if u.startswith("http://"):
        return "https://" + u[len("http://") :]
    return u


def _normalize_videoshot_index(values: list[int]) -> list[int]:
    """剥离 B 站 videoshot 索引/pvdata 开头的重复前导 0 哨兵，使 index[k] 与第 k 张瓦片 1:1 对应。"""
    if len(values) >= 2 and values[0] == 0 and values[1] == 0:
        return values[1:]
    return values


def parse_pvdata_timestamps(raw: bytes) -> list[int]:
    """解包 B 站二进制 videoshot pvdata（大端 uint16 `>H`），并剥离重复前导 0 哨兵。"""
    if not raw or len(raw) < 2:
        return []
    count = len(raw) // 2
    vals = list(struct.unpack(f">{count}H", raw[: count * 2]))
    return _normalize_videoshot_index(vals)


def _parse_fps(raw_fps: Any) -> float:
    """解析 B 站 DASH frameRate 字符串（如 '60.000'、'30000/1001'）为浮点帧率。"""
    if raw_fps is None:
        return 0.0
    if isinstance(raw_fps, (int, float)):
        return float(raw_fps) if raw_fps > 0 else 0.0
    text = str(raw_fps).strip()
    if not text:
        return 0.0
    try:
        if "/" in text:
            num_s, den_s = text.split("/", 1)
            den = float(den_s)
            if den <= 0:
                return 0.0
            val = float(num_s) / den
            return round(val, 3) if val > 0 else 0.0
        val = float(text)
        return round(val, 3) if val > 0 else 0.0
    except (ValueError, TypeError, ZeroDivisionError):
        return 0.0


class BiliClient:
    """B 站统一协议与采集客户端（v2.0）。"""

    def __init__(
        self,
        sessdata: str = "",
        timeout: int = 15,
        interval: float = 0.5,
        extra_cookies: dict[str, str] | None = None,
    ):
        self._sessdata = (sessdata or "").strip()
        self.timeout = max(1, int(timeout))
        self.interval = max(0.0, float(interval))

        cookies: dict[str, str] = {}
        if self._sessdata:
            cookies["SESSDATA"] = self._sessdata
        if extra_cookies:
            for k, v in extra_cookies.items():
                key = str(k or "").strip()
                val = str(v or "").strip()
                if not key or not val:
                    continue
                if key == "SESSDATA" and self._sessdata:
                    continue
                cookies[key] = val
        if not self._sessdata and "SESSDATA" in cookies:
            self._sessdata = cookies["SESSDATA"]

        self.transport = BiliTransport(
            timeout=self.timeout,
            interval=self.interval,
            cookies=cookies,
        )
        self.signer = WbiSigner(
            self.transport,
            get_json_fn=lambda url, **kw: self.get_json(url, **kw),
        )
        self._meta_lock = threading.Lock()
        self._cid_meta_map: dict[int, tuple[int, str]] = {}

    # -----------------------------------------------------------------
    # 底层传输与签名委托
    # -----------------------------------------------------------------

    def media_headers(self) -> dict[str, str]:
        """供 ffmpeg / 媒体下载使用的请求头（携带登录态 Cookie）。"""
        headers = {"Referer": "https://www.bilibili.com/", "User-Agent": UA}
        cookie = self.transport.get_cookie_header()
        if cookie:
            headers["Cookie"] = cookie
        return headers

    def request_raw(self, url: str, headers: dict[str, str] | None = None) -> bytes:
        return self.transport.request_raw(url, headers=headers)

    def get_json(
        self,
        url: str,
        headers: dict[str, str] | None = None,
        retries: int = 2,
    ) -> dict[str, Any]:
        return self.transport.get_json(
            url,
            headers=headers,
            retries=retries,
            request_fn=self.request_raw,
        )

    def ensure_buvid(self) -> None:
        self.signer.ensure_buvid()

    def wbi_keys(self) -> tuple[str, str]:
        return self.signer.get_wbi_keys()

    def wbi_sign(self, params: dict[str, Any]) -> dict[str, str]:
        return self.signer.sign(params)

    def check_cookie_refresh(self) -> dict[str, Any]:
        return self.signer.check_cookie_refresh()

    # -----------------------------------------------------------------
    # 链接 / 短链解析
    # -----------------------------------------------------------------

    def resolve_ref(self, ref_or_url: str) -> str:
        """从任意文本或短链中提取 BV/av 号，保留 `?p=N` 分 P 参数。"""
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
                    final_url, raw = self.transport.resolve_redirect(
                        b23_url,
                        max_redirects=5,
                        stop_predicate=lambda u: bool(BV_RE.search(u) or AV_RE.search(u)),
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
            except Exception as exc:
                logger.debug(f"解析短链失败 {b23_url}: {exc}")

        match = BV_RE.search(text)
        if match:
            return with_page(match.group(0), page)
        match = AV_RE.search(text)
        if match:
            return with_page(f"av{match.group(1)}", page)
        return text

    # -----------------------------------------------------------------
    # 元数据 & 标签
    # -----------------------------------------------------------------

    def get_video_meta(self, ref: str, page: int | None = None) -> RawVideoMeta:
        explicit_page = page or extract_page_number(ref)
        raw_id = self.resolve_ref(ref)
        resolved_page = explicit_page or extract_page_number(raw_id) or 1
        video_id = raw_id.split("?", 1)[0]

        if video_id.startswith("BV"):
            url = f"https://api.bilibili.com/x/web-interface/view?bvid={urllib.parse.quote(video_id)}"
        elif video_id.lower().startswith("av"):
            url = f"https://api.bilibili.com/x/web-interface/view?aid={urllib.parse.quote(video_id[2:])}"
        else:
            raise ValueError(f"无法识别的 B 站视频标识: {ref}")

        self.ensure_buvid()
        payload = self.get_json(url)
        data = payload.get("data") or {}
        if not data:
            raise RuntimeError(f"获取视频信息失败: {payload.get('message')}")

        raw_pages = data.get("pages") or []
        page_idx = min(max(1, resolved_page), len(raw_pages) or 1)
        p_data = raw_pages[page_idx - 1] if raw_pages else data
        stat = data.get("stat") or {}
        owner = data.get("owner") or {}

        series_title = str(data.get("title") or "")
        part_title = str(p_data.get("part") or "").strip()
        if len(raw_pages) > 1 and part_title:
            series_title = f"{series_title}｜P{page_idx} {part_title}"

        actual_bvid = str(data.get("bvid") or video_id)
        tid = int(data.get("tid") or 0)
        tid_v2 = int(data.get("tid_v2") or 0)
        raw_tname = str(data.get("tname") or data.get("tname_v2") or "").strip()
        tname = resolve_tname(tid, tid_v2, raw_tname)
        cover_url = _normalize_https_url(str(data.get("pic") or ""))
        page_list = [
            {
                "page": idx,
                "part": str(p.get("part") or "").strip(),
                "duration": int(p.get("duration") or 0),
            }
            for idx, p in enumerate(raw_pages, start=1)
        ]

        meta = RawVideoMeta(
            bvid=actual_bvid,
            aid=int(data.get("aid") or 0),
            cid=int(p_data.get("cid") or data.get("cid") or 0),
            title=series_title,
            desc=str(data.get("desc") or ""),
            up_name=str(owner.get("name") or ""),
            up_uid=int(owner.get("mid") or 0),
            duration=int(p_data.get("duration") or data.get("duration") or 0),
            pubdate=int(data.get("pubdate") or 0),
            page=page_idx,
            page_count=len(raw_pages) or 1,
            tid=tid,
            tid_v2=tid_v2,
            tname=tname,
            tags=self.get_tags(actual_bvid),
            views=int(stat.get("view") or 0),
            danmaku=int(stat.get("danmaku") or 0),
            replies=int(stat.get("reply") or 0),
            likes=int(stat.get("like") or 0),
            coins=int(stat.get("coin") or 0),
            favorites=int(stat.get("favorite") or 0),
            shares=int(stat.get("share") or 0),
            cover_url=cover_url,
            pages=page_list,
        )

        if meta.aid:
            with self._meta_lock:
                if len(self._cid_meta_map) >= 128:
                    self._cid_meta_map.clear()
                if meta.cid:
                    self._cid_meta_map[meta.cid] = (meta.aid, meta.bvid)
                for p in raw_pages:
                    p_cid = int(p.get("cid") or 0)
                    if p_cid:
                        self._cid_meta_map[p_cid] = (meta.aid, meta.bvid)
        return meta

    def get_tags(self, bvid: str) -> list[str]:
        """获取视频标签列表，失败时静默返回空列表。"""
        try:
            payload = self.get_json(
                f"https://api.bilibili.com/x/tag/archive/tags?bvid={urllib.parse.quote(bvid)}"
            )
            return [
                str(item.get("tag_name") or "").strip()
                for item in payload.get("data") or []
                if str(item.get("tag_name") or "").strip()
            ]
        except Exception:
            return []

    # -----------------------------------------------------------------
    # 字幕 & 官方分段看点 (view_points)
    # -----------------------------------------------------------------

    @staticmethod
    def _parse_view_points(data: dict[str, Any]) -> list[dict[str, Any]]:
        raw_vps = data.get("view_points") or []
        view_points: list[dict[str, Any]] = []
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
            img_url = _normalize_https_url(str(vp.get("imgUrl") or vp.get("img_url") or ""))
            view_points.append(
                {
                    "from": start,
                    "to": end,
                    "content": content,
                    "img_url": img_url,
                }
            )
        return view_points

    def get_player_extras(self, bvid: str, cid: int) -> tuple[SubtitleTrack, list[dict[str, Any]]]:
        """一次性抓取字幕与官方分段看点（wbi/v2 -> player/v2 双接口兜底）。"""
        self.ensure_buvid()
        sub_list: list[dict[str, Any]] = []
        view_points: list[dict[str, Any]] = []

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

        sub_url = _normalize_https_url(str(chosen.get("subtitle_url") or ""))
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

    def get_subtitles(self, bvid: str, cid: int) -> list[RawSubtitleItem]:
        """兼容接口：仅返回字幕条目列表。"""
        return self.get_subtitle_track(bvid, cid).items

    # -----------------------------------------------------------------
    # 弹幕 & 评论（含附图提取与置顶去重）
    # -----------------------------------------------------------------

    def get_danmaku(self, cid: int) -> list[RawDanmakuItem]:
        """获取视频全部 XML 弹幕。"""
        url = f"https://api.bilibili.com/x/v1/dm/list.so?oid={int(cid)}"
        try:
            raw = self.request_raw(url)
            text = raw.decode("utf-8", "replace")
        except Exception:
            return []

        items: list[RawDanmakuItem] = []
        for match in re.finditer(r'<d p="([^",]+)[^>]*>([^<]+)</d>', text):
            try:
                t = float(match.group(1))
                content = html.unescape(match.group(2)).strip()
                if content:
                    items.append(RawDanmakuItem(time_point=t, text=content))
            except Exception:
                continue
        return items

    def get_comments(
        self,
        aid: int,
        limit: int = 40,
        sort: int = 2,
        max_pages: int = 3,
    ) -> list[RawComment]:
        """获取置顶评论与热门/最新评论，提取评论区附图并严格去重。"""
        self.ensure_buvid()
        comments: list[RawComment] = []
        seen_rpids: set[int] = set()
        seen_texts: set[str] = set()

        def parse_item(item: dict[str, Any], pinned: bool = False) -> None:
            if not isinstance(item, dict):
                return
            rpid = int(item.get("rpid") or 0)
            if rpid > 0 and rpid in seen_rpids:
                return

            member = item.get("member") or {}
            uname = str(member.get("uname") or "观众")
            content_node = item.get("content") or {}
            text = str(content_node.get("message") or "").strip()
            like = int(item.get("like") or 0)

            raw_pics = content_node.get("pictures") or []
            pictures: list[CommentImage] = []
            for pic in raw_pics:
                if not isinstance(pic, dict):
                    continue
                img_url = _normalize_https_url(str(pic.get("img_src") or ""))
                if not img_url or not img_url.startswith("https://"):
                    continue
                pictures.append(
                    CommentImage(
                        url=img_url,
                        width=int(pic.get("img_width") or 0),
                        height=int(pic.get("img_height") or 0),
                        author=uname,
                        pinned=pinned,
                        like=like,
                    )
                )

            if not text and not pictures:
                return
            if text and text in seen_texts:
                return

            if rpid > 0:
                seen_rpids.add(rpid)
            if text:
                seen_texts.add(text)

            sub_replies: list[str] = []
            for reply in item.get("replies") or []:
                msg = str(((reply.get("content") or {}).get("message")) or "").strip()
                if msg:
                    sub_replies.append(msg[:300])

            max_len = 2400 if pinned else 1200
            comments.append(
                RawComment(
                    uname=uname,
                    content=text[:max_len],
                    like=like,
                    pinned=pinned,
                    replies=sub_replies[:3],
                    pictures=pictures,
                )
            )

        page = 1
        while len(comments) < limit and page <= max(1, int(max_pages)):
            url = (
                f"https://api.bilibili.com/x/v2/reply?type=1&oid={int(aid)}"
                f"&pn={page}&ps=20&sort={int(sort)}&nohot=1"
            )
            try:
                payload = self.get_json(url)
            except Exception:
                break
            data = payload.get("data") or {}
            if page == 1:
                for top in data.get("top_replies") or []:
                    parse_item(top, pinned=True)
                top_upper = (data.get("top") or {}).get("upper")
                if isinstance(top_upper, dict):
                    parse_item(top_upper, pinned=True)

            replies = data.get("replies") or []
            if not replies:
                break
            for rep in replies:
                parse_item(rep, pinned=False)
                if len(comments) >= limit:
                    break
            page += 1

        if len(comments) < limit and limit >= 30 and sort != 0:
            try:
                payload = self.get_json(
                    f"https://api.bilibili.com/x/v2/reply?type=1&oid={int(aid)}&pn=1&ps=20&sort=0&nohot=1"
                )
                for rep in (payload.get("data") or {}).get("replies") or []:
                    parse_item(rep, pinned=False)
                    if len(comments) >= limit:
                        break
            except Exception:
                pass

        return comments[:limit]

    # -----------------------------------------------------------------
    # PBP 高能进度条 & videoshot 预览雪碧图
    # -----------------------------------------------------------------

    @staticmethod
    def _extract_pbp_payload(payload: Any) -> dict[str, Any]:
        """兼容 2026 `r=loader` modules 封装与旧版平铺 PBP JSON，返回含 step_sec/events 的字典。"""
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

    def get_pbp(self, cid: int, aid: int = 0, bvid: str = "") -> dict[str, Any]:
        """获取 B 站高能进度条（PBP）曲线数据（2026 `r=loader` 协议 + 404 静默 debug）。"""
        self.ensure_buvid()
        cid_int = int(cid or 0)
        if not cid_int:
            return {}

        aid_int = int(aid or 0)
        bvid_str = str(bvid or "").strip()
        if not aid_int:
            with self._meta_lock:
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
        """获取 B 站进度条预览雪碧图索引，必要时自动拉取并解包二进制 pvdata 时间戳。"""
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
                img_url = _normalize_https_url(str(img or ""))
                if img_url:
                    images.append(img_url)
            if not images:
                return None

            pvdata_url = _normalize_https_url(str(data.get("pvdata") or ""))

            raw_index = data.get("index") or []
            index: list[int] = []
            for ts in raw_index:
                try:
                    index.append(int(ts))
                except (TypeError, ValueError):
                    continue
            index = _normalize_videoshot_index(index)

            if not index and pvdata_url:
                try:
                    raw_pv = self.request_raw(pvdata_url)
                    index = parse_pvdata_timestamps(raw_pv)
                except Exception as exc:
                    logger.debug(f"拉取 videoshot pvdata 失败 ({pvdata_url}): {exc}")

            shot = VideoShot(
                images=images,
                index=index,
                pvdata_url=pvdata_url,
                img_x_len=int(data.get("img_x_len") or 10),
                img_y_len=int(data.get("img_y_len") or 10),
                img_x_size=int(data.get("img_x_size") or 160),
                img_y_size=int(data.get("img_y_size") or 90),
            )
            return shot if shot.ok else None
        except Exception as exc:
            logger.warning(f"获取 videoshot 失败 bvid={bvid} cid={cid}: {exc}")
            return None

    # -----------------------------------------------------------------
    # playurl DASH 精准选流
    # -----------------------------------------------------------------

    def get_stream_info(
        self,
        bvid: str,
        cid: int,
        purpose: StreamPurpose = StreamPurpose.SHARP_1080P30,
    ) -> StreamInfo:
        """按取流目标精准挑选 DASH 音视频流。

        - `SHARP_1080P30`: 优先 `height <= 1080` 最高分辨率 -> `fps <= 35` -> AVC -> 最低码率；
        - `FAST_720P`: 优先 `480 <= height <= 720`（720P > 480P > 最低 >720P > 360P）-> `fps <= 35` -> AVC -> 最低码率；
        - `AUDIO_ONLY`: 最高码率音频 + 最轻量化兜底视频流。
        """
        self.ensure_buvid()
        if not self._sessdata:
            target_qn = 32
        elif purpose == StreamPurpose.FAST_720P:
            target_qn = 64
        elif purpose == StreamPurpose.AUDIO_ONLY:
            target_qn = 32
        else:
            target_qn = 80

        params = self.wbi_sign(
            {"bvid": bvid, "cid": cid, "qn": target_qn, "fnval": 4048, "fourk": 1}
        )
        url = f"https://api.bilibili.com/x/player/wbi/playurl?{urllib.parse.urlencode(params)}"
        payload = self.get_json(url)
        data = payload.get("data") or {}
        dash = data.get("dash") or {}

        videos = [v for v in dash.get("video") or [] if v.get("baseUrl") or v.get("base_url")]
        chosen_video: dict[str, Any] | None = None

        if videos:
            def _effective_res(item: dict[str, Any]) -> int:
                w = int(item.get("width") or 0)
                h = int(item.get("height") or 0)
                return min(w, h) if (w > 0 and h > 0) else h

            if purpose == StreamPurpose.SHARP_1080P30:
                def rank_sharp(item: dict[str, Any]) -> tuple[int, int, int, int, int]:
                    res = _effective_res(item)
                    in_cap = 1 if 0 < res <= 1080 else 0
                    res_score = res if in_cap else (-res if res > 0 else -(10**9))
                    fps_ok = 1 if _parse_fps(item.get("frameRate") or item.get("frame_rate")) <= 35.0 else 0
                    codec_ok = 1 if int(item.get("codecid") or 0) in (7, 0) else 0
                    bw = int(item.get("bandwidth") or 0)
                    return (in_cap, res_score, fps_ok, codec_ok, -bw)

                chosen_video = max(videos, key=rank_sharp)

            elif purpose == StreamPurpose.FAST_720P:
                def rank_fast(item: dict[str, Any]) -> tuple[int, int, int, int, int]:
                    res = _effective_res(item)
                    if 480 <= res <= 720:
                        tier, res_score = 3, res
                    elif res > 720:
                        tier, res_score = 2, -res
                    elif res > 0:
                        tier, res_score = 1, res
                    else:
                        tier, res_score = 0, 0
                    fps_ok = 1 if _parse_fps(item.get("frameRate") or item.get("frame_rate")) <= 35.0 else 0
                    codec_ok = 1 if int(item.get("codecid") or 0) in (7, 0) else 0
                    bw = int(item.get("bandwidth") or 0)
                    return (tier, res_score, fps_ok, codec_ok, -bw)

                chosen_video = max(videos, key=rank_fast)

            else:  # StreamPurpose.AUDIO_ONLY
                def rank_lightest(item: dict[str, Any]) -> tuple[int, int, int, int]:
                    bw = int(item.get("bandwidth") or 0)
                    res = _effective_res(item)
                    codec_ok = 1 if int(item.get("codecid") or 0) in (7, 0) else 0
                    fps_ok = 1 if _parse_fps(item.get("frameRate") or item.get("frame_rate")) <= 35.0 else 0
                    return (
                        -(bw if bw > 0 else 10**12),
                        -(res if res > 0 else 10**9),
                        codec_ok,
                        fps_ok,
                    )

                chosen_video = max(videos, key=rank_lightest)

        video_url: str | None = None
        width = height = bandwidth = codecid = 0
        fps = 0.0
        quality = int(data.get("quality") or 0)

        if chosen_video is not None:
            video_url = str(chosen_video.get("baseUrl") or chosen_video.get("base_url"))
            width = int(chosen_video.get("width") or 0)
            height = int(chosen_video.get("height") or 0)
            fps = _parse_fps(chosen_video.get("frameRate") or chosen_video.get("frame_rate"))
            bandwidth = int(chosen_video.get("bandwidth") or 0)
            codecid = int(chosen_video.get("codecid") or 0)
            quality = int(chosen_video.get("id") or quality)

        audio_url: str | None = None
        audios = [a for a in dash.get("audio") or [] if a.get("baseUrl") or a.get("base_url")]
        if audios:
            best_audio = max(audios, key=lambda x: int(x.get("bandwidth") or 0))
            audio_url = str(best_audio.get("baseUrl") or best_audio.get("base_url"))

        if not video_url:
            durls = [d for d in data.get("durl") or [] if d.get("url")]
            if durls:
                video_url = str(durls[0]["url"])

        return StreamInfo(
            video_url=video_url,
            audio_url=audio_url,
            width=width,
            height=height,
            fps=fps,
            quality=quality,
            bandwidth=bandwidth,
            codecid=codecid,
        )

    def get_stream_urls(
        self,
        bvid: str,
        cid: int,
        purpose: StreamPurpose = StreamPurpose.SHARP_1080P30,
    ) -> tuple[str | None, str | None]:
        """兼容接口：返回 (video_url, audio_url)。"""
        info = self.get_stream_info(bvid, cid, purpose=purpose)
        return info.video_url, info.audio_url

    # -----------------------------------------------------------------
    # 热门榜 & 首页推荐流（用于发现与线上回归测试）
    # -----------------------------------------------------------------

    @staticmethod
    def _normalize_feed_item(item: dict[str, Any]) -> dict[str, Any] | None:
        if not isinstance(item, dict):
            return None
        bvid = str(item.get("bvid") or "").strip()
        if not bvid:
            return None
        goto = str(item.get("goto") or "").strip()
        if goto and goto != "av":
            return None
        owner = item.get("owner") or {}
        stat = item.get("stat") or {}
        tid = int(item.get("tid") or 0)
        tid_v2 = int(item.get("tid_v2") or 0)
        raw_tname = str(item.get("tname") or item.get("tname_v2") or "").strip()
        return {
            "bvid": bvid,
            "aid": int(item.get("aid") or item.get("id") or 0),
            "cid": int(item.get("cid") or 0),
            "title": str(item.get("title") or "").strip(),
            "up_name": str(owner.get("name") or "").strip(),
            "up_uid": int(owner.get("mid") or 0),
            "duration": int(item.get("duration") or 0),
            "tid": tid,
            "tid_v2": tid_v2,
            "tname": resolve_tname(tid, tid_v2, raw_tname),
            "views": int(stat.get("view") or 0),
            "cover_url": _normalize_https_url(str(item.get("pic") or "")),
        }

    def get_popular_feed(self, limit: int = 10) -> list[dict[str, Any]]:
        """获取 B 站综合热门视频列表。"""
        self.ensure_buvid()
        cap = max(1, min(50, int(limit)))
        url = f"https://api.bilibili.com/x/web-interface/popular?pn=1&ps={cap}"
        try:
            payload = self.get_json(url, retries=1)
            if payload.get("code") not in (None, 0):
                return []
            raw_list = (payload.get("data") or {}).get("list") or []
            results: list[dict[str, Any]] = []
            for item in raw_list:
                norm = self._normalize_feed_item(item)
                if norm is not None:
                    results.append(norm)
                if len(results) >= cap:
                    break
            return results
        except Exception as exc:
            logger.warning(f"获取热门视频流失败: {exc}")
            return []

    def get_homepage_feed(self, limit: int = 10) -> list[dict[str, Any]]:
        """获取 B 站首页推荐流（登录态下为个性化推荐）。"""
        self.ensure_buvid()
        cap = max(1, min(30, int(limit)))
        try:
            params = self.wbi_sign(
                {
                    "ps": cap,
                    "fresh_idx": 1,
                    "fresh_idx_1h": 1,
                    "fetch_row": 1,
                    "feed_version": "V8",
                    "homepage_ver": 1,
                }
            )
            url = (
                "https://api.bilibili.com/x/web-interface/wbi/index/top/feed/rcmd"
                f"?{urllib.parse.urlencode(params)}"
            )
            payload = self.get_json(url, retries=1)
            if payload.get("code") not in (None, 0):
                return []
            raw_items = (payload.get("data") or {}).get("item") or []
            results: list[dict[str, Any]] = []
            for item in raw_items:
                norm = self._normalize_feed_item(item)
                if norm is not None:
                    results.append(norm)
                if len(results) >= cap:
                    break
            return results
        except Exception as exc:
            logger.warning(f"获取首页推荐流失败: {exc}")
            return []


__all__ = [
    "BV_RE",
    "AV_RE",
    "B23_RE",
    "PAGE_RE",
    "extract_page_number",
    "with_page",
    "parse_pvdata_timestamps",
    "BiliClient",
]
