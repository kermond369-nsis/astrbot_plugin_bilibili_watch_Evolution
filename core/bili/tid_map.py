"""B 站分区 ID（tid / tid_v2）与中文分区名/宏观大类映射表。

B 站新版接口在部分视频上仅返回 tid / tid_v2 而不返回 tname；
本模块提供标准分区字典兜底及宏观类别归类，供内容分类器与可信度评估使用。
"""

from __future__ import annotations

TID_MAP: dict[int, str] = {
    # 游戏
    4: "游戏",
    17: "单机游戏",
    171: "电子竞技",
    172: "手机游戏",
    65: "网络游戏",
    173: "桌游棋牌",
    121: "GMV",
    136: "音游",
    19: "Mugen",
    # 知识 / 科技 / 数码
    36: "知识",
    188: "科技",
    201: "科学科普",
    124: "社科·法律·心理",
    207: "财经商业",
    208: "校园学习",
    209: "职业职场",
    228: "人文历史",
    95: "数码",
    230: "软件应用",
    231: "计算机技术",
    232: "科工机械",
    233: "极客DIY",
    122: "野生技术协会",
    # 动画 / 音乐 / 舞蹈 / 鬼畜
    1: "动画",
    24: "MAD·AMV",
    25: "MMD·3D",
    47: "短片·手书",
    27: "综合",
    3: "音乐",
    28: "原创音乐",
    31: "翻唱",
    29: "现场",
    30: "VOCALOID·UTAU",
    193: "MV",
    59: "演奏",
    130: "音乐综合",
    129: "舞蹈",
    20: "宅舞",
    154: "舞蹈综合",
    119: "鬼畜",
    22: "鬼畜调教",
    26: "音MAD",
    # 生活 / 美食 / 影视 / 时尚 / 汽车 / 运动 / 动物
    160: "生活",
    138: "搞笑",
    21: "日常",
    211: "美食",
    76: "美食制作",
    212: "美食侦探",
    254: "亲子",
    181: "影视",
    182: "影视杂谈",
    183: "影视剪辑",
    155: "时尚",
    157: "美妆护肤",
    158: "穿搭",
    223: "汽车",
    176: "汽车生活",
    234: "运动",
    235: "运动综合",
    217: "动物综合",
    # 资讯
    202: "资讯热点",
    203: "环球",
    204: "社会",
    205: "综合资讯",
}

TID_V2_MAP: dict[int, str] = {
    2064: "手机游戏",
    2079: "单机游戏",
    2098: "科技资讯",
    2103: "数码科技",
}

_GAME_TIDS = {4, 17, 171, 172, 65, 173, 121, 136, 19}
_GAME_TID_V2S = {2064, 2079}

_TECH_SCIENCE_TIDS = {36, 188, 201, 124, 208, 209, 228, 95, 230, 231, 232, 233, 122}
_TECH_SCIENCE_TID_V2S = {2098, 2103}

_NEWS_FINANCE_TIDS = {202, 203, 204, 205, 207}

_ANIME_MUSIC_TIDS = {
    1, 24, 25, 47, 27,
    3, 28, 31, 29, 30, 193, 59, 130,
    129, 20, 154,
    119, 22, 26,
}

_LIFE_TIDS = {
    160, 138, 21,
    211, 76, 212, 254,
    181, 182, 183,
    155, 157, 158,
    223, 176,
    234, 235,
    217,
}


def resolve_tname(tid: int, tid_v2: int = 0, raw_tname: str = "") -> str:
    """解析中文分区名：若 raw_tname 非空则直接返回，否则按 tid / tid_v2 映射兜底。"""
    cleaned = str(raw_tname or "").strip()
    if cleaned:
        return cleaned
    try:
        tid_int = int(tid or 0)
    except (TypeError, ValueError):
        tid_int = 0
    try:
        tid_v2_int = int(tid_v2 or 0)
    except (TypeError, ValueError):
        tid_v2_int = 0

    if tid_int in TID_MAP:
        return TID_MAP[tid_int]
    if tid_v2_int in TID_V2_MAP:
        return TID_V2_MAP[tid_v2_int]
    if tid_v2_int in TID_MAP:
        return TID_MAP[tid_v2_int]
    return ""


def macro_category(tid: int, tid_v2: int = 0, tname: str = "") -> str:
    """将分区归类为宏观内容类别之一：game / tech_science / anime_music / news_finance / life / other。"""
    try:
        tid_int = int(tid or 0)
    except (TypeError, ValueError):
        tid_int = 0
    try:
        tid_v2_int = int(tid_v2 or 0)
    except (TypeError, ValueError):
        tid_v2_int = 0

    if tid_int in _GAME_TIDS or tid_v2_int in _GAME_TID_V2S:
        return "game"
    if tid_int in _TECH_SCIENCE_TIDS or tid_v2_int in _TECH_SCIENCE_TID_V2S:
        return "tech_science"
    if tid_int in _NEWS_FINANCE_TIDS:
        return "news_finance"
    if tid_int in _ANIME_MUSIC_TIDS:
        return "anime_music"
    if tid_int in _LIFE_TIDS:
        return "life"

    name = resolve_tname(tid_int, tid_v2_int, tname)
    low = name.lower()
    if not low:
        return "other"

    if any(k in low for k in ("游戏", "电竞", "电子竞技", "桌游", "音游", "gmv", "mugen")):
        return "game"
    if any(
        k in low
        for k in (
            "科技", "数码", "科学", "科普", "软件", "计算机", "科工", "机械",
            "极客", "社科", "校园学习", "职业职场", "人文历史", "知识", "野生技术",
        )
    ):
        return "tech_science"
    if any(k in low for k in ("资讯", "财经", "商业", "环球", "社会", "热点", "新闻")):
        return "news_finance"
    if any(
        k in low
        for k in (
            "动画", "动漫", "番剧", "手书", "mad", "mmd", "amv",
            "音乐", "翻唱", "vocaloid", "utau", "mv", "宅舞", "舞蹈", "鬼畜", "演奏",
        )
    ) or name in ("现场", "综合"):
        return "anime_music"
    if any(
        k in low
        for k in (
            "生活", "搞笑", "日常", "美食", "亲子", "影视",
            "美妆", "护肤", "穿搭", "时尚", "汽车", "运动", "动物", "萌宠",
        )
    ):
        return "life"
    return "other"


__all__ = [
    "TID_MAP",
    "TID_V2_MAP",
    "resolve_tname",
    "macro_category",
]
