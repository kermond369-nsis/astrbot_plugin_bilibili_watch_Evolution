"""UP 主主页信息、近期投稿查询与按昵称搜索（UP Extractor）。

优先采用游客高容忍的 card 接口获取基本信息，WBI 签名获取近期投稿；
同时提供 `search_up_by_name` 支撑 `bilibili_up` LLM 工具的按昵称检索能力。
"""

from __future__ import annotations

import html
import re
import urllib.parse
from dataclasses import dataclass, field
from typing import Any

from astrbot.api import logger

from core.bili.api import BiliClient, _normalize_https_url

UID_QUERY_RE = re.compile(r"(?i)^\s*(?:uid)?\s*[:：]?\s*(\d+)\s*$")
SPACE_RE = re.compile(r"space\.bilibili\.com/(\d+)")
_HTML_TAG_RE = re.compile(r"<[^>]+>")


@dataclass
class UpProfile:
    uid: int
    name: str
    sign: str
    level: int
    fans: int
    archive_count: int = 0
    recent_archives: list[str] = field(default_factory=list)


def normalize_up_query(query: str) -> str:
    """宽容解析用户输入的 UP 主查询：uid:123 / uid 123 / 123 / 空间链接 / 昵称关键字。"""
    text = str(query or "").strip()
    match_space = SPACE_RE.search(text)
    if match_space:
        return match_space.group(1)
    match_uid = UID_QUERY_RE.match(text)
    if match_uid:
        return match_uid.group(1)
    return text


def fetch_up_profile(client: BiliClient, uid: int) -> UpProfile:
    """获取 UP 主主页信息与近 5 条近期投稿。"""
    client.ensure_buvid()
    uid_int = int(uid)

    url_card = f"https://api.bilibili.com/x/web-interface/card?mid={uid_int}"
    payload = client.get_json(url_card)
    data = payload.get("data") or {}
    card = data.get("card") or {}

    name = str(card.get("name") or "")
    sign = str(card.get("sign") or "")
    level = int(((card.get("level_info") or {}).get("current_level")) or 0)
    fans = int(card.get("fans") or data.get("follower") or 0)
    archive_count = int(data.get("archive_count") or 0)

    archives: list[str] = []
    try:
        params = client.wbi_sign(
            {
                "mid": uid_int,
                "ps": 5,
                "pn": 1,
                "order": "pubdate",
            }
        )
        url_arc = f"https://api.bilibili.com/x/space/wbi/arc/search?{urllib.parse.urlencode(params)}"
        arc_payload = client.get_json(
            url_arc,
            headers={"Referer": f"https://space.bilibili.com/{uid_int}"},
        )
        arc_data = arc_payload.get("data") or {}
        vlist = (arc_data.get("list") or {}).get("vlist") or []
        for item in vlist[:5]:
            title = str(item.get("title") or "").strip()
            if title:
                archives.append(title[:80])
        if not archive_count:
            archive_count = int((arc_data.get("page") or {}).get("count") or 0)
    except Exception as exc:
        logger.warning(f"获取 UP 投稿失败 uid={uid_int}: {exc}")

    if not name:
        raise ValueError(f"未找到 UID {uid_int} 的公开信息或接口受限")

    return UpProfile(
        uid=uid_int,
        name=name,
        sign=sign,
        level=level,
        fans=fans,
        archive_count=archive_count,
        recent_archives=archives,
    )


def search_up_by_name(
    client: BiliClient,
    keyword: str,
    limit: int = 5,
) -> list[dict[str, Any]]:
    """按昵称关键字搜索 B 站 UP 主（WBI search/type），出错时优雅降级返回空列表。"""
    kw = str(keyword or "").strip()
    if not kw:
        return []
    cap = max(1, min(20, int(limit)))

    client.ensure_buvid()
    try:
        params = client.wbi_sign(
            {
                "search_type": "bili_user",
                "keyword": kw,
                "page": 1,
                "page_size": cap,
            }
        )
        url = (
            "https://api.bilibili.com/x/web-interface/wbi/search/type"
            f"?{urllib.parse.urlencode(params)}"
        )
        payload = client.get_json(
            url,
            headers={"Referer": "https://search.bilibili.com/"},
            retries=1,
        )
        if payload.get("code") not in (None, 0):
            return []

        raw_results = (payload.get("data") or {}).get("result") or []
        users: list[dict[str, Any]] = []
        for item in raw_results:
            if not isinstance(item, dict):
                continue
            uid = int(item.get("mid") or 0)
            raw_name = str(item.get("uname") or item.get("name") or "")
            name = html.unescape(_HTML_TAG_RE.sub("", raw_name)).strip()
            if uid <= 0 or not name:
                continue
            official = item.get("official_verify")
            official_desc = (
                str(official.get("desc") or "").strip()
                if isinstance(official, dict)
                else ""
            )
            users.append(
                {
                    "uid": uid,
                    "name": name,
                    "sign": str(item.get("usign") or item.get("sign") or "").strip(),
                    "fans": int(item.get("fans") or 0),
                    "videos": int(item.get("videos") or 0),
                    "level": int(item.get("level") or 0),
                    "official_verify": official_desc,
                    "face": _normalize_https_url(str(item.get("upic") or item.get("face") or "")),
                }
            )
            if len(users) >= cap:
                break
        return users
    except Exception as exc:
        logger.warning(f"搜索 UP 主失败 keyword={kw!r}: {exc}")
        return []


__all__ = [
    "UID_QUERY_RE",
    "SPACE_RE",
    "UpProfile",
    "normalize_up_query",
    "fetch_up_profile",
    "search_up_by_name",
]
