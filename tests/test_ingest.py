"""v2.0 多源数据清洗、热度、评论、可信度、ASR 与流水线全离线单元测试。

零真实网络请求、零外部依赖，通过 `tests/stub` 模拟 `astrbot.api.logger`。
"""

from __future__ import annotations

import ast
import io
import json
import sys
import urllib.error
import urllib.request
from pathlib import Path
from unittest.mock import patch

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

STUB_ROOT = PROJECT_ROOT / "tests" / "stub"
if str(STUB_ROOT) not in sys.path:
    sys.path.insert(0, str(STUB_ROOT))

from core.ingest import (
    ASRResult,
    MimoASREngine,
    OpenAICompatibleASREngine,
    analyze_danmaku_peaks,
    analyze_pbp_peaks,
    assess_subtitle_trust,
    clean_and_merge_subtitles,
    clean_asr_transcript,
    clean_comments,
    clean_description,
    convert_asr_segments_to_subtitles,
    convert_asr_text_to_subtitles,
    extract_entities,
    extract_linked_bvids,
    extract_timeline_outlines,
    filter_raw_danmaku,
    is_sponsor_text,
    merge_heat_peaks,
    merge_outline_items,
    merge_subtitle_paragraphs,
    mine_axis_comments,
    parse_timestamp_to_seconds,
    run_ingest_pipeline,
    select_comment_images,
    summarize_comment_entities,
)
from core.models import (
    CleanedOutlineItem,
    CommentImage,
    HighEnergyPoint,
    RawComment,
    RawDanmakuItem,
    RawSubtitleItem,
    RawVideoMeta,
    SubtitleTrack,
)


class _FakeURLOpenResp:
    def __init__(self, payload: dict):
        self._raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")

    def read(self) -> bytes:
        return self._raw

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


# =====================================================================
# 1. 文本清洗、目录 `】` 残留修复与商单检测
# =====================================================================


def test_outline_bracket_artifact_fix_and_description():
    print(">>> [测试 1] 简介清洗与 `】` 括号残留修复...")
    raw_desc = """
    【00:00】 1. 开场导入
    【00:51】 2. 小克化身
    [02:10] - 3. 核心机制（低配）
    （03:45）4. 转阶段细节
    「05:00」 5. 压轴爆发
    『06:12』 6. 数值复盘
    <07:30> 7. 结论汇总
    08:00-09:15 8. 补充彩蛋
    【10:00 9. 尾声总结】

    【商务合作】邮箱：biz@example.com
    【玩家交流群】QQ群号：123456789
    https://item.taobao.com/item.htm?id=42
    #蔚蓝档案# #总力战# #攻略# #手游#
    """
    cleaned_desc = clean_description(raw_desc)
    assert "biz@example.com" not in cleaned_desc
    assert "QQ群号" not in cleaned_desc
    assert "taobao.com" not in cleaned_desc
    assert "#蔚蓝档案#" not in cleaned_desc
    assert "小克化身" in cleaned_desc

    # 16 行 / 1200 字上限
    huge_desc = "\n".join(f"第{i}行：" + "内容" * 80 for i in range(1, 25))
    capped = clean_description(huge_desc)
    assert len(capped) <= 1200 and len(capped.splitlines()) <= 16

    outlines = extract_timeline_outlines(raw_desc, source="desc")
    by_sec = {item.seconds: item for item in outlines}
    assert by_sec[0.0].title == "1. 开场导入", by_sec[0.0]
    assert by_sec[51.0].title == "2. 小克化身", f"】残留未清除: {by_sec[51.0]!r}"
    assert by_sec[130.0].title == "3. 核心机制（低配）", f"成对括号被误删: {by_sec[130.0]!r}"
    assert by_sec[225.0].title == "4. 转阶段细节", by_sec[225.0]
    assert by_sec[300.0].title == "5. 压轴爆发", by_sec[300.0]
    assert by_sec[372.0].title == "6. 数值复盘", by_sec[372.0]
    assert by_sec[450.0].title == "7. 结论汇总", by_sec[450.0]
    assert by_sec[480.0].title == "8. 补充彩蛋", by_sec[480.0]
    assert by_sec[600.0].title == "9. 尾声总结", by_sec[600.0]
    assert all(item.source == "desc" for item in outlines)

    # 非法时间戳校验
    assert parse_timestamp_to_seconds("01:25") == 85.0
    assert parse_timestamp_to_seconds("1:05:20") == 3920.0
    assert parse_timestamp_to_seconds("12:99") is None
    print("  -> 简介去噪与各类括号目录提取全部通过！")


def test_sponsor_detection_and_subtitle_merging():
    print(">>> [测试 2] 口播商单检测与字幕段落合并...")
    sponsor_samples = [
        "在进入正题之前，有请我们的甲方闪亮登场。",
        "非常感谢某某云对本期视频的赞助支持！",
        "本期视频由某某硬件品牌赞助播出。",
        "兄弟们先恰饭三十秒，马上回来讲干货。",
        "顺便推荐一个我一直自用的雷神加速器。",
        "通过置顶链接下单可享受首单专属优惠。",
        "点开评论区置顶即可领券立减一百元。",
        "感兴趣的朋友直接点击下方小黄车查看。",
        "结账时填写专属优惠码可以再打八折。",
        "下单记得使用我的口令领取限定赠品。",
    ]
    for sample in sponsor_samples:
        assert is_sponsor_text(sample), f"未识别商单口播: {sample}"

    normal_samples = [
        "今天我们来拆解一下最新的 GPU 架构与缓存设计。",
        "这波开局等费用回满，先放水星野再切主 C 输出。",
        "评论区可以聊聊你们对这次更新的真实看法。",
    ]
    for sample in normal_samples:
        assert not is_sponsor_text(sample), f"正常口播被误判为商单: {sample}"

    raw_subs = [
        RawSubtitleItem(start=0.0, end=2.0, content="   "),  # 前置空字幕不应污染 start
        RawSubtitleItem(start=2.0, end=5.0, content="就是说今天我们来拆解核心架构原理，"),
        RawSubtitleItem(start=5.2, end=8.0, content="然后呢最关键的问题在于内存带宽瓶颈。"),
        # 停顿 > 1.5s -> 切出商单段 1
        RawSubtitleItem(start=20.0, end=28.0, content="在看测试数据前，有请我们的甲方登场，本期视频由某某品牌赞助播出。"),
        # 连续商单段 2（间隔 1.0s <= 3.0s，应合并入同一 sponsor_range）
        RawSubtitleItem(start=29.0, end=38.0, content="点击评论区置顶领券下单，记得使用我的口令领取专属优惠码。"),
        # 正文继续
        RawSubtitleItem(start=45.0, end=52.0, content="回到实测环节，我们对比三张显卡的 4K 帧率表现。"),
    ]
    paragraphs, sponsor_ranges = clean_and_merge_subtitles(raw_subs, max_pause_gap=1.5)
    assert len(paragraphs) == 3, f"预期 3 段（合并连续商单或独立段），实际 {len(paragraphs)}: {paragraphs}"
    assert paragraphs[0].start_seconds == 2.0
    assert "就是说" not in paragraphs[0].text
    assert paragraphs[0].density_score > 1.0
    assert not paragraphs[0].is_sponsor
    assert paragraphs[1].is_sponsor
    assert not paragraphs[2].is_sponsor
    assert sponsor_ranges == [(20.0, 38.0)], f"商单区间异常: {sponsor_ranges}"

    # 独立多段商单（间隔大）保留为两个区间，相邻两段商单（间隔 <= 3s）合并为一个区间
    split_subs = [
        RawSubtitleItem(start=10.0, end=22.0, content="先恰饭二十秒，感谢某品牌赞助！"),
        RawSubtitleItem(start=30.0, end=60.0, content="正文开始讲解模型微调的核心步骤与评测指标。"),
        RawSubtitleItem(start=120.0, end=130.0, content="结尾再提醒一下通过置顶链接享专属优惠。"),
        RawSubtitleItem(start=132.0, end=142.0, content="下单记得使用我的口令领取专属优惠码。"),
    ]
    p2, r2 = clean_and_merge_subtitles(split_subs, max_pause_gap=1.5)
    assert [p.is_sponsor for p in p2] == [True, False, True, True]
    assert r2 == [(10.0, 22.0), (120.0, 142.0)]
    assert len(merge_subtitle_paragraphs(split_subs, max_pause_gap=1.5)) == 4
    print("  -> 商单识别、区间合并与向后兼容封装通过！")


# =====================================================================
# 2. 热度波峰（弹幕 + PBP 融合）
# =====================================================================


def test_heat_peaks_and_merge():
    print(">>> [测试 3] 弹幕/PBP 热度波峰分析与双源融合...")
    raw_dm = [
        RawDanmakuItem(time_point=-1.0, text="负时间无效"),
        RawDanmakuItem(time_point=1.0, text="1111"),
        RawDanmakuItem(time_point=2.0, text="啊"),
    ]
    for _ in range(12):
        raw_dm.append(RawDanmakuItem(time_point=45.0, text="前方高能泪目"))
        raw_dm.append(RawDanmakuItem(time_point=120.0, text="笑死我了草"))

    cleaned_dm = filter_raw_danmaku(raw_dm)
    assert len(cleaned_dm) == 24

    dm_peaks = analyze_danmaku_peaks(raw_dm, duration=240, top_n=4)
    assert len(dm_peaks) == 2
    assert all(p.source == "danmaku" for p in dm_peaks)

    pbp = {
        "step_sec": 10,
        "events": {
            "default": [
                0.2, 0.2, 0.2, 0.2, 1.0, 0.9,  # ~45s（与弹幕波峰邻近）
                0.2, 0.2, 0.2, 0.2, 0.2, 0.2,
                0.2, 0.2, 0.2, 0.2, 0.2, 0.2,
                0.2, 0.95, 0.8, 0.2, 0.2, 0.2,  # ~195s（独立 PBP 波峰）
            ]
        },
    }
    pbp_peaks = analyze_pbp_peaks(pbp, duration=240, top_n=4)
    assert len(pbp_peaks) == 2
    assert all(p.source == "pbp" for p in pbp_peaks)

    merged = merge_heat_peaks(dm_peaks, pbp_peaks, max_merged=8)
    assert len(merged) == 3, f"邻近波峰应融合而非重复: {merged}"
    assert merged[0].source == "merged", f"45s 双源互证应标记 merged: {merged[0]}"
    assert any(kw in ("前方高能", "泪目") for kw in merged[0].top_keywords)
    assert merged[1].source == "danmaku"
    assert merged[2].source == "pbp"

    # 上限裁剪
    many_dm = [HighEnergyPoint(float(i * 20), 5.0 - i * 0.1, [f"词{i}"], source="danmaku") for i in range(10)]
    capped = merge_heat_peaks(many_dm, [], max_merged=4)
    assert len(capped) == 4
    print("  -> 弹幕波峰、PBP 波峰与双源融合通过！")


# =====================================================================
# 3. 评论提纯、附图精选、关联 BV 号与文字轴挖掘
# =====================================================================


def test_comments_images_linked_bvids_and_axis_mining():
    print(">>> [测试 4] 评论提纯、置顶大图优先、关联 BV 与文字轴严格模式...")
    pinned_pics = [
        CommentImage(
            url=f"https://i0.hdslb.com/bfs/new_dyn/build_{i}.jpg",
            width=2372,
            height=1080,
        )
        for i in range(1, 6)
    ]
    # 置顶里混入一张 128x128 表情包，应被过滤
    pinned_pics.append(
        CommentImage(url="https://i0.hdslb.com/bfs/emote/small.png", width=128, height=128)
    )
    raw_comments = [
        RawComment(uname="路人A", content="第一", like=5),
        RawComment(uname="广告号", content="加QQ群领取返利优惠券", like=99),
        RawComment(
            uname="高赞观众",
            content="补充一下凹点细节，注意在 02:15 前留好费，专二也能稳定过。",
            like=80,
            pictures=[
                # 与置顶第 1 张重复（http vs https），应去重
                CommentImage(url="http://i0.hdslb.com/bfs/new_dyn/build_1.jpg", width=2372, height=1080),
                # 协议相对 URL 有效高赞补充图（应归一化为 https 并排在第 6 位）
                CommentImage(url="//i0.hdslb.com/bfs/new_dyn/extra_chart.jpg", width=1280, height=720),
                # 细长贴纸（height < 300），应过滤
                CommentImage(url="https://i0.hdslb.com/bfs/new_dyn/sticker.png", width=500, height=120),
            ],
        ),
        RawComment(
            uname="低赞带图路人",
            content="我也发一张截图试试",
            like=3,
            pictures=[
                CommentImage(url="https://i0.hdslb.com/bfs/new_dyn/low_like.jpg", width=1920, height=1080),
            ],
        ),
        RawComment(
            uname="BA攻略UP",
            content=(
                "参考原轴 BV1gmD8B8EFS 改的低配一刀轴：\n"
                "开局 4c 选牌 起手 减费 5.8 球 循环 9费 车白 2.55.9 转阶段 一刀收尾，"
                "角色练度与专武配置见下方 5 张置顶配装截图！"
            ),
            like=520,
            pinned=True,
            pictures=pinned_pics,
            replies=["补充：同系列高配版见 BV1AbCdEfGh1"],
        ),
    ]

    # clean_comments 完整保留置顶及 pictures（即使置顶在列表末尾）
    pinned, curated = clean_comments(raw_comments, max_count=12)
    assert pinned is not None and pinned.pinned
    assert len(pinned.pictures) == 6, "置顶评论 pictures 应完整保留"
    assert all("BA攻略UP" not in item for item in curated), "置顶评论不应混入普通精选评论"
    assert all("广告号" not in item for item in curated)

    # 纯图置顶评论（无文字）也应被保留
    pure_img_pinned, _ = clean_comments([
        RawComment(
            uname="纯图UP",
            content="   ",
            like=10,
            pinned=True,
            pictures=[CommentImage(url="https://i0.hdslb.com/bfs/only_pic.jpg", width=1920, height=1080)],
        )
    ])
    assert pure_img_pinned is not None and len(pure_img_pinned.pictures) == 1

    # select_comment_images：置顶 5 张 2372x1080 排最前，第 6 张为高赞去重后的大图，排除小表情与低赞图
    selected_imgs = select_comment_images(raw_comments, max_images=6)
    assert len(selected_imgs) == 6, f"预期 6 张图，实际 {len(selected_imgs)}: {selected_imgs}"
    assert [img.url for img in selected_imgs[:5]] == [
        f"https://i0.hdslb.com/bfs/new_dyn/build_{i}.jpg" for i in range(1, 6)
    ]
    assert all(img.pinned and img.author == "BA攻略UP" for img in selected_imgs[:5])
    assert selected_imgs[5].url == "https://i0.hdslb.com/bfs/new_dyn/extra_chart.jpg"
    assert not selected_imgs[5].pinned and selected_imgs[5].like == 80

    # v2.0.0：高赞热评纯梗图/空文案/AI换脸应被过滤，含榜单/参数正文的高赞图保留，纯图置顶始终保留
    meme_vs_data_comments = [
        RawComment(
            uname="梗图党A",
            content="哈哈哈哈笑死我了",
            like=999,
            pictures=[CommentImage(url="https://i0.hdslb.com/bfs/meme_1.jpg", width=1080, height=1080)],
        ),
        RawComment(
            uname="空文案图党",
            content="",
            like=888,
            pictures=[CommentImage(url="https://i0.hdslb.com/bfs/meme_2.jpg", width=1920, height=1080)],
        ),
        RawComment(
            uname="AI换脸恶搞",
            content="元宝AI把老弟换成帅哥了真离谱",
            like=777,
            pictures=[CommentImage(url="https://i0.hdslb.com/bfs/meme_3.jpg", width=1920, height=1080)],
        ),
        RawComment(
            uname="榜单课代表",
            content="附上AI无限竞技场最新模型排名榜单截图，GPT-6.2 排第 20 名",
            like=120,
            pictures=[CommentImage(url="https://i0.hdslb.com/bfs/real_rank.png", width=1400, height=800)],
        ),
    ]
    filtered_imgs = select_comment_images(meme_vs_data_comments, max_images=6)
    assert [img.url for img in filtered_imgs] == ["https://i0.hdslb.com/bfs/real_rank.png"], filtered_imgs

    # extract_linked_bvids：提取关联 BV 号，自动排除自身 meta.bvid 与 base64 噪音
    meta = RawVideoMeta(
        bvid="BV14KWC6hE9y",
        aid=1,
        cid=2,
        title="平民一刀格里高利tm3984",
        desc="自身链接 BV14KWC6hE9y 不应收录；前作参考BV1ZyXwVuTs9的思路，配队码：H4sIABV1234567890xyz",
        up_name="BA攻略UP",
        up_uid=100,
        duration=240,
        pubdate=0,
        tid=172,
        tname="手机游戏",
    )
    linked = extract_linked_bvids(meta, raw_comments)
    assert linked == ["BV1ZyXwVuTs9", "BV1gmD8B8EFS", "BV1AbCdEfGh1"], f"关联 BV 提取异常: {linked}"
    assert "BV14KWC6hE9y" not in linked

    # mine_axis_comments：skip_pinned=True 默认跳过 UP 主置顶轴，杜绝被误标成 B 档观众
    entities = extract_entities(meta, raw_comments)
    picked_default = mine_axis_comments(raw_comments, entities)
    assert all(ev.uname != "BA攻略UP" for ev in picked_default), (
        f"UP 主置顶评论被重复挖进 axis_comments: {picked_default}"
    )

    # skip_pinned=False 时才会包含置顶评论并标 is_up=True
    picked_with_pinned = mine_axis_comments(raw_comments, entities, skip_pinned=False)
    assert any(ev.uname == "BA攻略UP" and ev.is_up for ev in picked_with_pinned)

    # strict=False（游戏）可保留 1 赞真实手写文字轴
    ba_axis = RawComment(
        uname="帅气的李晓果",
        content=(
            "伊吹选牌 心（车白）4c auto完佳后 绿 心 芋 水白 车白 "
            "2.9心奈 4.5kei 5佳（车白）减费黑子 5.8绿 9球kei佳车白 3.11.1车白"
        ),
        like=1,
    )
    assert len(mine_axis_comments([ba_axis], entities, strict=False)) == 1

    # strict=True（非游戏 AI 资讯）拦截 0 赞低信号随机评论，保留高赞/多时间戳硬核总结
    ai_noise_zero_like = RawComment(
        uname="随机路人",
        content=(
            "我觉得这个大模型自动生成速度很快，对比了 1 2 3 4 5 6 个版本，"
            "希望后面继续优化顺序和费用，哈哈大家怎么看呢？"
        ),
        like=0,
    )
    ai_helpful_timecodes = RawComment(
        uname="课代表",
        content=(
            "整理一下本期发布会的完整时间轴和核心参数：\n"
            "00:35 模型架构顺序对比 128K 256K 1M 2M 4M 8M\n"
            "02:10 自动推理费用降低 50% 基准测试\n"
            "05:40 开源权重与 API 计费顺序说明\n"
            "08:20 总结与实测建议"
        ),
        like=1,
    )
    ai_helpful_high_like = RawComment(
        uname="资深读者",
        content=(
            "补充本期核心数据轴与参数顺序：1. 上下文 1M 费用降 60%，"
            "2. 自动缓存命中率提升至 92%，3. 阶段一到阶段三延迟分别从 420ms 降到 180ms 120ms 95ms。"
        ),
        like=25,
    )
    ai_request_spam = RawComment(
        uname="伸手党",
        content="deepseek 帮我生成一份文字轴，包含起手循环顺序和 01:00 02:00 03:00 全部时间点！",
        like=50,
    )
    strict_picked = mine_axis_comments(
        [ai_noise_zero_like, ai_helpful_timecodes, ai_helpful_high_like, ai_request_spam],
        strict=True,
    )
    picked_names = {ev.uname for ev in strict_picked}
    assert "随机路人" not in picked_names, "strict 模式未过滤 0 赞噪音评论"
    assert "伸手党" not in picked_names, "AI 请求评论不应被当作文字轴"
    assert "课代表" in picked_names and "资深读者" in picked_names
    print("  -> 评论提纯、置顶配装图优先、关联 BV 与严格文字轴过滤全部通过！")


# =====================================================================
# 4. 字幕可信度与音乐/舞蹈分区豁免
# =====================================================================


def test_subtitle_trust_and_music_tname_exemption():
    print(">>> [测试 5] 字幕可信度校验（AI 错配拦截 + tname 音乐/舞蹈豁免）...")
    ba_meta = RawVideoMeta(
        bvid="BV1MwxY63Eu9",
        aid=1,
        cid=2,
        title="【转载|蔚蓝档案】蓝甲赛特塔124层 水伊吹+心【制约解除作战】",
        desc="",
        up_name="UP",
        up_uid=1,
        duration=374,
        pubdate=0,
        tname="手机游戏",
        tags=["总力战", "碧蓝档案", "攻略"],
    )
    comments = [
        RawComment(uname="A", content="赛特塔水伊吹太稳了，车白生存靠心奈", like=10),
        RawComment(uname="B", content="赛特塔水伊吹这轴确实舒服", like=8),
    ]
    assert "赛特塔" in summarize_comment_entities(comments)

    fitness = "".join(
        f"第{i}组训练要做五分化，把全身练一遍，注意肌肉恢复和组数安排。" for i in range(40)
    )
    bad_ai_track = SubtitleTrack(
        items=[
            RawSubtitleItem(start=i * 2.0, end=i * 2.0 + 2.0, content=fitness[i * 20 : i * 20 + 20])
            for i in range(40)
        ],
        source="ai",
        lang="ai-zh",
    )
    trust_bad = assess_subtitle_trust(bad_ai_track, ba_meta, comments)
    assert trust_bad.level == "suspect" and not trust_bad.usable

    # 正常 AI 字幕命中实体 -> ok
    good_ai_track = SubtitleTrack(
        items=[RawSubtitleItem(start=0.0, end=5.0, content="蓝甲赛特塔124层，水伊吹与心奈作业演示。")],
        source="ai",
        lang="ai-zh",
    )
    trust_good = assess_subtitle_trust(good_ai_track, ba_meta, comments)
    assert trust_good.level == "ok" and trust_good.usable and trust_good.entity_hits

    # 官方字幕 -> official
    assert assess_subtitle_trust(
        SubtitleTrack(items=good_ai_track.items, source="official"), ba_meta, comments
    ).level == "official"

    # ASR 无交集长文本 -> weak（仍 usable，不拦截）
    asr_track = SubtitleTrack(items=bad_ai_track.items, source="asr")
    trust_asr = assess_subtitle_trust(asr_track, ba_meta, comments)
    assert trust_asr.level == "weak" and trust_asr.usable

    # 音乐/舞蹈分区 tname 豁免（即使 tags 为空！）
    for tname in ("音乐综合", "翻唱", "舞蹈", "MV"):
        music_meta = RawVideoMeta(
            bvid="BV1Music",
            aid=2,
            cid=3,
            title="夏日海风原创单曲完整版现场演绎",
            desc="",
            up_name="歌手",
            up_uid=2,
            duration=200,
            pubdate=0,
            tname=tname,
            tags=[],
        )
        t_music = assess_subtitle_trust(bad_ai_track, music_meta, [])
        assert t_music.level == "ok", f"tname={tname} 应触发音乐/舞蹈豁免，实际 {t_music}"

    # 非音乐英文词 "MVVM" 不应误触发 MV 豁免
    mvvm_meta = RawVideoMeta(
        bvid="BV1MVVM",
        aid=3,
        cid=4,
        title="深入理解前端架构设计模式与状态管理实战精讲",
        desc="",
        up_name="前端",
        up_uid=3,
        duration=300,
        pubdate=0,
        tname="计算机技术",
        tags=["MVVM", "架构设计", "前端开发"],
    )
    assert assess_subtitle_trust(bad_ai_track, mvvm_meta, []).level == "suspect"
    print("  -> 字幕可信度评估与 tname/tags 音乐舞蹈豁免通过！")


# =====================================================================
# 5. ASR 引擎（verbose_json + 400/422 重试）与领域隔离术语表
# =====================================================================


def test_asr_engines_and_domain_scoped_glossary():
    print(">>> [测试 6] OpenAI ASR verbose_json/回退、MiMo 与领域隔离 BA 术语表...")
    assert ASRResult(text="hi").segments == []

    engine = OpenAICompatibleASREngine(
        api_key="sk-test",
        base_url="https://asr.example/v1",
        model="whisper-1",
    )

    # 6.1 verbose_json 正常解析 segments（过滤空段、修正 end < start）
    sent_bodies: list[bytes] = []

    def fake_verbose(req, timeout=30):
        sent_bodies.append(req.data)
        return _FakeURLOpenResp({
            "text": "",
            "duration": 15.0,
            "language": "zh",
            "segments": [
                {"start": 0.0, "end": 4.5, "text": " 第一句 "},
                {"start": 4.5, "end": 4.0, "text": "时间倒置修复"},
                {"start": 5.0, "end": 6.0, "text": "   "},
            ],
        })

    with patch.object(urllib.request, "urlopen", side_effect=fake_verbose):
        res = engine.transcribe(b"FAKE_MP3", audio_format="mp3", language="zh")

    assert len(sent_bodies) == 1
    assert b'name="response_format"\r\n\r\nverbose_json\r\n' in sent_bodies[0]
    assert res.segments == [(0.0, 4.5, "第一句"), (4.5, 4.5, "时间倒置修复")]
    assert res.text == "第一句 时间倒置修复"
    assert res.duration_seconds == 15.0

    # 6.2 HTTP 400 & 422 去掉 response_format 重试一次并成功
    for code in (400, 422):
        bodies: list[bytes] = []

        def make_retry(err_code: int):
            def _call(req, timeout=30):
                bodies.append(req.data)
                if len(bodies) == 1:
                    raise urllib.error.HTTPError(
                        req.full_url,
                        err_code,
                        "Bad Request",
                        {},
                        io.BytesIO(b'{"error":"verbose_json unsupported"}'),
                    )
                return _FakeURLOpenResp({"text": "回退转录成功", "duration": 8.0})

            return _call

        with patch.object(urllib.request, "urlopen", side_effect=make_retry(code)):
            fb = engine.transcribe(b"FAKE_MP3")
        assert len(bodies) == 2 and b"verbose_json" in bodies[0] and b"response_format" not in bodies[1]
        assert fb.text == "回退转录成功" and fb.segments == []

    # 6.3 HTTP 401 不重试
    bodies_401: list[bytes] = []

    def fake_401(req, timeout=30):
        bodies_401.append(req.data)
        raise urllib.error.HTTPError(req.full_url, 401, "Unauthorized", {}, io.BytesIO(b"bad key"))

    with patch.object(urllib.request, "urlopen", side_effect=fake_401):
        try:
            engine.transcribe(b"FAKE_MP3")
            raise AssertionError("HTTP 401 应抛出 RuntimeError")
        except RuntimeError as exc:
            assert "401" in str(exc) and len(bodies_401) == 1

    # 6.4 MiMo 引擎离线校验
    mimo = MimoASREngine(api_key="mimo-key")
    with patch.object(
        urllib.request,
        "urlopen",
        return_value=_FakeURLOpenResp({
            "choices": [{"message": {"content": "小米语音识别测试"}}],
            "usage": {"seconds": 3.5},
        }),
    ):
        mres = mimo.transcribe(b"WAV", audio_format="wav", language="zh")
    assert mres.text == "小米语音识别测试" and mres.duration_seconds == 3.5 and mres.segments == []

    # 6.5 领域隔离 BA 术语表：非 BA 视频（无论是否传 domain_hints）都绝不篡改“大招充能”
    genshin_raw = "雷电将军开大招充能循环拉满！啊啊啊啊啊啊请不吝点赞谢谢观看"
    c_genshin_hint = clean_asr_transcript(genshin_raw, domain_hints="原神 4.8 深渊攻略")
    c_genshin_no_hint = clean_asr_transcript(genshin_raw)
    assert "大招充能" in c_genshin_hint and "EX技能充能" not in c_genshin_hint
    assert "大招充能" in c_genshin_no_hint and "EX技能充能" not in c_genshin_no_hint
    assert "请不吝点赞" not in c_genshin_hint and "啊啊啊啊啊啊" not in c_genshin_hint

    # BA 视频（显式 domain_hints 或文本本身含 BA 语境词）启用 BA 术语表
    ba_raw = "神色，先森！今天总力赞用邻战爱利丝，白子·带扣开大招充能！"
    c_ba_hint = clean_asr_transcript("这里开大招充能爆发", domain_hints="蔚蓝档案 总力战")
    c_ba_self = clean_asr_transcript(ba_raw)
    assert "EX技能充能" in c_ba_hint
    assert "Sensei" in c_ba_self and "总力战" in c_ba_self and "临战" in c_ba_self
    assert "爱丽丝" in c_ba_self and "白子（骑行）" in c_ba_self and "EX技能充能" in c_ba_self

    # 字幕转换（全文断句 + segments 真实时间戳 + offset）
    subs_text = convert_asr_text_to_subtitles(
        "第一句先讲开局。第二句分析核心！第三句做总结。",
        total_duration=60.0,
        domain_hints="科技评测",
    )
    assert len(subs_text) == 3 and subs_text[0].start == 0.0 and subs_text[-1].end == 60.0

    subs_seg = convert_asr_segments_to_subtitles(
        [
            (1.0, 4.0, "这波开大招充能效率很高"),
            (5.0, 7.0, "请不吝点赞订阅我的频道谢谢观看"),
            (8.0, 11.5, "对比那维来特伤害"),
        ],
        offset=30.0,
        domain_hints="原神 深渊",
        custom_glossary={"那维来特": "那维莱特"},
    )
    assert len(subs_seg) == 2
    assert subs_seg[0].start == 31.0 and "大招充能" in subs_seg[0].content
    assert subs_seg[1].start == 38.0 and "那维莱特" in subs_seg[1].content
    print("  -> ASR 引擎重试机制与领域隔离术语清洗通过！")


# =====================================================================
# 6. 端到端流水线（3s 邻近目录去重、真实夹具回归）
# =====================================================================


def test_pipeline_3s_outline_dedup_and_e2e():
    print(">>> [测试 7] 流水线 3s 目录邻近去重与端到端全信号集成...")
    # 独立验证 merge_outline_items 3 秒边界
    merged_outlines = merge_outline_items(
        [
            CleanedOutlineItem(seconds=50.0, title="官方章节A", source="official"),
            CleanedOutlineItem(seconds=52.0, title="简介重复A(差2s)", source="desc"),
            CleanedOutlineItem(seconds=53.0, title="置顶重复A(差3s)", source="pinned"),
            CleanedOutlineItem(seconds=53.1, title="新章节B(差3.1s)", source="desc"),
        ],
        proximity_seconds=3.0,
    )
    assert [(o.seconds, o.title, o.source) for o in merged_outlines] == [
        (50.0, "官方章节A", "official"),
        (53.1, "新章节B(差3.1s)", "desc"),
    ]

    # 场景 A：非游戏知识/科技视频（带官方章节 + 【00:51】简介 + 商单口播 + 0 赞噪音评论 + PBP/弹幕）
    meta_news = RawVideoMeta(
        bvid="BV1wZ1sz6ECD",
        aid=100,
        cid=200,
        title="AI 周报：小克化身与最新开源模型实测",
        desc=(
            "【00:00】 1. 本期导览\n"
            "【00:51】 2. 小克化身\n"
            "【03:00】 3. 开源模型对比\n"
            "扩展阅读见 BV1reW66yEVZ\n"
        ),
        up_name="科技日报",
        up_uid=88,
        duration=300,
        pubdate=1700000000,
        tname="科技资讯",
        tags=["AI", "人工智能", "小克化身"],
    )
    view_points = [
        {"from": 0, "to": 50, "content": "开场导览"},
        {"from": 50, "to": 180, "content": "小克化身深度解析"},  # 与简介 00:51 仅差 1s，官方优先！
    ]
    subs_news = [
        RawSubtitleItem(start=0.0, end=20.0, content="欢迎来到本期 AI 周报，今天我们先看小克化身的最新版本更新与核心能力。"),
        RawSubtitleItem(start=25.0, end=50.0, content="先恰饭三十秒，本期视频由某某云赞助播出，通过置顶链接享专属优惠。"),
        RawSubtitleItem(start=55.0, end=175.0, content="回到小克化身实测环节，这次代码推理与工具调用准确率大幅提升，关键在于长上下文稳定性。"),
        RawSubtitleItem(start=185.0, end=290.0, content="最后看开源模型对比结果，各项基准跑分与推理成本表现非常清晰。"),
    ]
    comments_news = [
        RawComment(
            uname="科技日报",
            content="【00:52】 置顶重复章节\n【04:00】 4. 置顶补充章节",
            like=200,
            pinned=True,
        ),
        RawComment(
            uname="0赞路人",
            content="我觉得这个自动工具循环顺序挺有意思的，1 2 3 4 5 6 方面都有提升，大家加油！",
            like=0,
        ),
        RawComment(
            uname="野生目录君",
            content="03:02 简介重复忽略\n04:30 5. 评论区彩蛋总结\n04:50 6. 片尾花絮",
            like=30,
        ),
        RawComment(
            uname="单时间点观众",
            content="02:10 这里的图表太清楚了",
            like=15,
        ),
    ]
    dm_news = [RawDanmakuItem(time_point=60.0, text="前方高能") for _ in range(8)]
    pbp_news = {"step_sec": 30, "events": {"default": [0.2, 0.2, 1.0, 0.2, 0.2, 0.2, 0.2, 0.9, 0.2, 0.2]}}

    bundle_news = run_ingest_pipeline(
        meta_news,
        subs_news,
        comments_news,
        dm_news,
        subtitle_track=SubtitleTrack(items=subs_news, source="ai", lang="ai-zh"),
        view_points=view_points,
        pbp_data=pbp_news,
        is_gameplay_hint=False,
    )

    assert bundle_news.subtitle_trust is not None and bundle_news.subtitle_trust.level == "ok"
    assert not bundle_news.gameplay
    assert bundle_news.linked_bvids == ["BV1reW66yEVZ"]
    assert bundle_news.sponsor_ranges == [(25.0, 50.0)]
    assert any(p.is_sponsor for p in bundle_news.subtitles)
    assert bundle_news.words_per_minute > 0.0
    assert bundle_news.subtitle_coverage_ratio > 0.0

    # 目录验证：0s/50s 取官方，51s(desc)/52s(pinned)/182s(comment) 被 3s 邻近去重，180s(desc)/240s(pinned)/270s(comment)/290s(comment) 保留，130s 单时间戳评论忽略
    outline_map = {o.seconds: (o.title, o.source) for o in bundle_news.timestamps_outline}
    assert outline_map[0.0] == ("开场导览", "official")
    assert outline_map[50.0] == ("小克化身深度解析", "official")
    assert 51.0 not in outline_map and 52.0 not in outline_map
    assert outline_map[180.0] == ("3. 开源模型对比", "desc")
    assert 182.0 not in outline_map
    assert outline_map[240.0] == ("4. 置顶补充章节", "pinned")
    assert outline_map[270.0] == ("5. 评论区彩蛋总结", "comment")
    assert outline_map[290.0] == ("6. 片尾花絮", "comment")
    assert 130.0 not in outline_map
    assert bundle_news.has_outline

    # strict=True 过滤了 0 赞随机评论，且跳过置顶
    assert bundle_news.axis_comments == [], f"非游戏视频不应被 0 赞噪音污染: {bundle_news.axis_comments}"
    assert len(bundle_news.high_energy_points) >= 2

    # 场景 B：错配 AI 字幕在流水线中被剔除
    fitness = "".join(f"第{i}组健身训练肌肉恢复。" for i in range(40))
    bad_subs = [RawSubtitleItem(start=float(i * 2), end=float(i * 2 + 2), content=fitness[i * 12 : i * 12 + 12]) for i in range(40)]
    bundle_suspect = run_ingest_pipeline(
        meta_news,
        bad_subs,
        [],
        [],
        subtitle_track=SubtitleTrack(items=bad_subs, source="ai", lang="ai-zh"),
        is_gameplay_hint=False,
    )
    assert bundle_suspect.subtitle_trust is not None and bundle_suspect.subtitle_trust.level == "suspect"
    assert bundle_suspect.subtitles == []
    assert bundle_suspect.total_subtitle_words == 0
    assert bundle_suspect.words_per_minute == 0.0
    print("  -> 3s 目录去重、商单剔除统计、strict 文字轴与错配字幕剥离全部通过！")


# =====================================================================
# 7. 代码规范校验：禁止导入内置 logging
# =====================================================================


def test_no_builtin_logging_import():
    print(">>> [测试 8] 检查 core/ingest/* 与 tests/test_ingest.py 零 logging 导入...")
    owned_files = [
        PROJECT_ROOT / "core/ingest/__init__.py",
        PROJECT_ROOT / "core/ingest/text.py",
        PROJECT_ROOT / "core/ingest/heat.py",
        PROJECT_ROOT / "core/ingest/comments.py",
        PROJECT_ROOT / "core/ingest/trust.py",
        PROJECT_ROOT / "core/ingest/asr.py",
        PROJECT_ROOT / "core/ingest/pipeline.py",
        Path(__file__).resolve(),
    ]
    for path in owned_files:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert alias.name != "logging" and not alias.name.startswith("logging."), (
                        f"{path} 导入了内置 logging"
                    )
            elif isinstance(node, ast.ImportFrom):
                mod = node.module or ""
                assert mod != "logging" and not mod.startswith("logging."), (
                    f"{path} 从内置 logging 导入"
                )
    print("  -> logging 规范检查通过！")


def run_all_tests():
    print("=" * 56)
    print("开始执行 v2.0 Ingest 子系统全量离线单元测试...")
    print("=" * 56)
    test_outline_bracket_artifact_fix_and_description()
    test_sponsor_detection_and_subtitle_merging()
    test_heat_peaks_and_merge()
    test_comments_images_linked_bvids_and_axis_mining()
    test_subtitle_trust_and_music_tname_exemption()
    test_asr_engines_and_domain_scoped_glossary()
    test_pipeline_3s_outline_dedup_and_e2e()
    test_no_builtin_logging_import()
    print("=" * 56)
    print("[PASS] All 8 v2.0 ingest test suites passed successfully!")
    print("=" * 56)


if __name__ == "__main__":
    run_all_tests()
