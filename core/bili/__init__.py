"""Bilibili 协议与数据采集子系统（core.bili）。

聚合导出传输层、认证与 WBI 签名、分区映射、视频采集客户端、卡片解析与 UP 主查询能力。
"""

from core.bili.api import (
    AV_RE,
    B23_RE,
    BV_RE,
    PAGE_RE,
    BiliClient,
    extract_page_number,
    parse_pvdata_timestamps,
    with_page,
)
from core.bili.auth import (
    CREDENTIAL_FILE,
    MIXIN_KEY_ENC_TAB,
    BiliQrLoginService,
    CredentialManager,
    PollResult,
    QrCodeSession,
    WbiSigner,
    render_qr_png,
)
from core.bili.card import extract_bilibili_card_url
from core.bili.tid_map import TID_MAP, TID_V2_MAP, macro_category, resolve_tname
from core.bili.transport import (
    REDIRECT_STATUSES,
    UA,
    BiliTransport,
    _IPv4HTTPConnection,
    _IPv4HTTPSConnection,
    _SSL_CONTEXT,
)
from core.bili.up import (
    UpProfile,
    fetch_up_profile,
    normalize_up_query,
    search_up_by_name,
)

__all__ = [
    # transport
    "UA",
    "REDIRECT_STATUSES",
    "_IPv4HTTPConnection",
    "_IPv4HTTPSConnection",
    "_SSL_CONTEXT",
    "BiliTransport",
    # auth
    "CREDENTIAL_FILE",
    "MIXIN_KEY_ENC_TAB",
    "CredentialManager",
    "QrCodeSession",
    "PollResult",
    "render_qr_png",
    "BiliQrLoginService",
    "WbiSigner",
    # tid_map
    "TID_MAP",
    "TID_V2_MAP",
    "resolve_tname",
    "macro_category",
    # api
    "BV_RE",
    "AV_RE",
    "B23_RE",
    "PAGE_RE",
    "extract_page_number",
    "with_page",
    "parse_pvdata_timestamps",
    "BiliClient",
    # card
    "extract_bilibili_card_url",
    # up
    "UpProfile",
    "normalize_up_query",
    "fetch_up_profile",
    "search_up_by_name",
]
