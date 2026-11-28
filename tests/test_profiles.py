"""v2.0 内容分类、分析档案策略与 Prompt 引擎离线单测（无网络、无 ffmpeg、无 PIL）。

覆盖：
1. plan_frame_count 曲线与 frame_plan 一致性及零跨包依赖；
2. 提问时间点提取（hh:mm:ss、mm:ss、全角冒号、X分Y秒、X分半、第X分钟、N秒/Ns）；
3. 游戏实况评分与真实样本修复（BV14KWC6hE9y、BV1MwxY63Eu9、BV1QU1JzgE1Z、BV1KY1tzWEK5）；
4. 四大内容大类全路由与真实样本验证（BV14KWC6hE9y / BV1QU1JzgE1Z / BV1wZ1sz6ECD /
   BV1reW66yEVZ / BV1KY1tzWEK5 / 纯播客 / 剥离字幕知识视频）；
5. AnalysisProfile 档案注册表、GatingRouter 门面与 pick_system_prompt；
6. dual_hud + comment_board 证据索引、UP主置顶与观众 B 档隔离、分P目录、顶部提问；
7. AI 字幕错字校正提示与商单广告段落略过；
8. fallback_image_indices 优先保留 comment_board + dual_hud + scene；
9. build_delivery_instruction 三种交付风格与三工具显式提示（bilibili_frame/transcript/up）。
"""

from __future__ import annotations

import ast
import sys
from dataclasses import replace
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

STUB_ROOT = PROJECT_ROOT / "tests" / "stub"
if str(STUB_ROOT) not in sys.path:
    sys.path.insert(0, str(STUB_ROOT))

from core.vision.selector import plan_frame_count as vision_plan_frame_count
from core.models import (
    CleanedOutlineItem,
    CleanedSubtitleParagraph,
    CleanedVideoBundle,
    CommentEvidence,
    CommentImage,
    ContentCategory,
    EvidenceBundle,
    GatingPlan,
    HighEnergyPoint,
    ProcessingMode,
    RawComment,
    RawSubtitleItem,
    RawVideoMeta,
    SheetInfo,
    StreamPurpose,
    SubtitleTrack,
    SubtitleTrust,
)
from core.profiles import (
    GAMEPLAY_SYSTEM_PROMPT,
    KNOWLEDGE_SYSTEM_PROMPT,
    SPEECH_SYSTEM_PROMPT,
    VISUAL_MEME_SYSTEM_PROMPT,
    AnalysisProfile,
    GameplayProfile,
    GatingRouter,
    KnowledgeProfile,
    SpeechProfile,
    VisualMemeProfile,
    build_analysis_input,
    build_delivery_instruction,
    classify_and_plan,
    collect_anchor_timestamps,
    extract_question_timestamps,
    fallback_image_indices,
    get_profile,
    has_knowledge_visual_cue,
    is_gameplay,
    pick_system_prompt,
    plan_frame_count,
    score_gameplay,
)


# ---------------------------------------------------------------------
# 真实视频样本工厂
# ---------------------------------------------------------------------


def _make_subtitles(count: int, chars_each: int = 40, step: float = 10.0) -> list[CleanedSubtitleParagraph]:
    return [
        CleanedSubtitleParagraph(
            start_seconds=i * step,
            end_seconds=i * step + step * 0.9,
            text=f"第{i}段测试口播内容" + "字" * max(0, chars_each - 9),
        )
        for i in range(count)
    ]


def _fixture_bv14kwc6he9y() -> CleanedVideoBundle:
    """BV14KWC6hE9y：蔚蓝档案实机一刀 TM3984（置顶文字轴 + 5 张练度图 + 关联参考 BV，无口播字幕）。"""
    meta = RawVideoMeta(
        bvid="BV14KWC6hE9y",
        aid=1001,
        cid=2001,
        title="平民一刀格里高利tm3984",
        desc="配置都在置顶，参考轴见评论区",
        up_name="蔚蓝档案作业君",
        up_uid=10001,
        duration=248,
        pubdate=1700000000,
        tid=172,
        tid_v2=2064,
        tname="手机游戏",
        tags=["蔚蓝档案", "总力战", "格里高利", "手游"],
    )
    pinned_pics = [
        CommentImage(
            url=f"https://i0.hdslb.com/bfs/new_dyn/build_{i}.jpg",
            width=2372,
            height=1080,
            author=meta.up_name,
            pinned=True,
            like=88,
        )
        for i in range(1, 6)
    ]
    pinned = RawComment(
        uname=meta.up_name,
        content="文字轴参考 BV1gmD8B8EFS，起手选牌水花/春锅/亚子，4c auto 后循环，练度见附图。",
        like=88,
        pinned=True,
        pictures=pinned_pics,
    )
    return CleanedVideoBundle(
        meta=meta,
        clean_desc=meta.desc,
        timestamps_outline=[],
        subtitles=[],
        pinned_comment=pinned,
        curated_comments=["@观众甲（赞 21）：这套平民练度抄完了，感谢作业"],
        high_energy_points=[HighEnergyPoint(time_point=132.0, intensity=3.2, top_keywords=["暴击", "稳了"])],
        subtitle_coverage_ratio=0.0,
        has_outline=False,
        total_subtitle_words=0,
        subtitle_track=SubtitleTrack(items=[], source="none"),
        subtitle_trust=SubtitleTrust(level="none", reasons=["无字幕"]),
        axis_comments=[
            CommentEvidence(
                uname="热心抄作业路人",
                like=15,
                content="01:12 处可以先开水星野再转水花，容错更高",
                reason="疑似文字轴、时间点/数值密集",
            )
        ],
        comment_images=pinned_pics,
        linked_bvids=["BV1gmD8B8EFS"],
        words_per_minute=0.0,
    )


def _fixture_bv1mwx() -> RawVideoMeta:
    """BV1MwxY63Eu9：蔚蓝档案蓝甲赛特塔 124 层制约解除作战。"""
    return RawVideoMeta(
        bvid="BV1MwxY63Eu9",
        aid=1002,
        cid=2002,
        title="【转载|蔚蓝档案】蓝甲赛特塔124层 水伊吹+心【制约解除作战】",
        desc="ケイが強ければチャリコ抜けると思う",
        up_name="G大调椭圆算子",
        up_uid=10002,
        duration=374,
        pubdate=1700000000,
        tid=172,
        tname="手机游戏",
        tags=["ブルアカ", "战术对抗赛", "教程攻略", "速通", "总力战", "碧蓝档案"],
    )


def _fixture_bv1qu1jzge1z() -> CleanedVideoBundle:
    """BV1QU1JzgE1Z：边狱巴士游戏杂谈（高语速 311 wpm + desc 含 base64 配队码）。"""
    meta = RawVideoMeta(
        bvid="BV1QU1JzgE1Z",
        aid=1003,
        cid=2003,
        title="【边杂谈】什么是边狱巴士最没用的系统",
        desc="随便聊聊边狱巴士里存在感最低的机制\n配队码：H4sIAAAAAAAAA1234567890abcdef+/==",
        up_name="边狱杂谈UP",
        up_uid=10003,
        duration=540,
        pubdate=1700000000,
        tid=172,
        tid_v2=2064,
        tname="手机游戏",
        tags=["游戏杂谈", "边狱巴士", "边狱公司"],
    )
    subs = _make_subtitles(45, chars_each=62, step=11.0)
    return CleanedVideoBundle(
        meta=meta,
        clean_desc=meta.desc,
        timestamps_outline=[
            CleanedOutlineItem(seconds=15.0, title="开场引出主题", source="desc"),
            CleanedOutlineItem(seconds=180.0, title="系统机制分析", source="desc"),
        ],
        subtitles=subs,
        pinned_comment=None,
        curated_comments=["@观众乙（赞 45）：确实这系统基本没人点过"],
        high_energy_points=[],
        subtitle_coverage_ratio=0.86,
        has_outline=True,
        total_subtitle_words=2790,
        subtitle_track=SubtitleTrack(
            items=[RawSubtitleItem(0.0, 5.0, "今天聊聊边狱巴士最没用的系统")],
            source="ai",
            lang="ai-zh",
        ),
        subtitle_trust=SubtitleTrust(level="ok", reasons=["AI 字幕与标题共享专有名词"]),
        words_per_minute=311.0,
    )


def _fixture_bv1wz1sz6ecd() -> CleanedVideoBundle:
    """BV1wZ1sz6ECD：科技/科普硬核知识视频（字幕丰富 + 科技科普分区 + 官方章节）。"""
    meta = RawVideoMeta(
        bvid="BV1wZ1sz6ECD",
        aid=1004,
        cid=2004,
        title="一口气看懂快充协议与USB-C硬件规范演进原理",
        desc="深入拆解 PD3.1、PPS 充电协议参数与硬件架构对比",
        up_name="硬核科普频道",
        up_uid=10004,
        duration=620,
        pubdate=1700000000,
        tid=201,
        tname="科学科普",
        tags=["科普", "充电", "硬件", "协议"],
    )
    subs = _make_subtitles(40, chars_each=55, step=14.0)
    return CleanedVideoBundle(
        meta=meta,
        clean_desc=meta.desc,
        timestamps_outline=[
            CleanedOutlineItem(seconds=10.0, title="协议标准发展", source="official"),
            CleanedOutlineItem(seconds=240.0, title="电压电流参数对比", source="official"),
        ],
        official_chapters=[
            CleanedOutlineItem(seconds=10.0, title="协议标准发展", source="official"),
            CleanedOutlineItem(seconds=240.0, title="电压电流参数对比", source="official"),
        ],
        subtitles=subs,
        pinned_comment=None,
        curated_comments=[],
        high_energy_points=[],
        subtitle_coverage_ratio=0.88,
        has_outline=True,
        total_subtitle_words=2200,
        subtitle_track=SubtitleTrack(
            items=[RawSubtitleItem(0.0, 5.0, "今天讲快充协议原理")],
            source="ai",
            lang="ai-zh",
        ),
        subtitle_trust=SubtitleTrust(level="ok", reasons=["AI 字幕"]),
        words_per_minute=212.9,
    )


def _fixture_bv1rew66yevz() -> CleanedVideoBundle:
    """BV1reW66yEVZ：AI/数码科技日报评测视频（字幕丰富 + 评论附图）。"""
    meta = RawVideoMeta(
        bvid="BV1reW66yEVZ",
        aid=1005,
        cid=2005,
        title="AI日报：新一代大模型架构解析与实测跑分对比",
        desc="覆盖 OpenAI 与开源芯片推理速度实测数据",
        up_name="科技观察员",
        up_uid=10005,
        duration=480,
        pubdate=1700000000,
        tid=95,
        tid_v2=2098,
        tname="科技资讯",
        tags=["AI", "日报", "评测", "科技"],
    )
    subs = _make_subtitles(35, chars_each=50, step=12.0)
    imgs = [CommentImage(url="https://i0.hdslb.com/bfs/chart1.jpg", width=1600, height=900, pinned=True)]
    return CleanedVideoBundle(
        meta=meta,
        clean_desc=meta.desc,
        timestamps_outline=[],
        subtitles=subs,
        pinned_comment=None,
        curated_comments=[],
        high_energy_points=[],
        subtitle_coverage_ratio=0.84,
        has_outline=False,
        total_subtitle_words=1750,
        subtitle_track=SubtitleTrack(
            items=[RawSubtitleItem(0.0, 5.0, "本期AI日报汇总最新模型跑分")],
            source="ai",
            lang="ai-zh",
        ),
        subtitle_trust=SubtitleTrust(level="ok", reasons=["AI 字幕"]),
        comment_images=imgs,
        words_per_minute=218.8,
    )


def _fixture_bv1ky1tzwek5() -> CleanedVideoBundle:
    """BV1KY1tzWEK5：空洞骑士丝之歌官方上线预告（tid=17 单机游戏，无字幕）。"""
    meta = RawVideoMeta(
        bvid="BV1KY1tzWEK5",
        aid=1006,
        cid=2006,
        title="【IGN】《空洞骑士：丝之歌》「悲恸之海」上线预告",
        desc="Team Cherry 官方预告片公开",
        up_name="IGN中国",
        up_uid=10006,
        duration=118,
        pubdate=1700000000,
        tid=17,
        tid_v2=2079,
        tname="单机游戏",
        tags=["单机游戏", "空洞骑士", "丝之歌", "预告"],
    )
    return CleanedVideoBundle(
        meta=meta,
        clean_desc=meta.desc,
        timestamps_outline=[],
        subtitles=[],
        pinned_comment=None,
        curated_comments=["@玩家丙（赞 666）：终于等到了！"],
        high_energy_points=[HighEnergyPoint(time_point=64.0, intensity=4.5, top_keywords=["来了", "卧槽"])],
        subtitle_coverage_ratio=0.0,
        has_outline=False,
        total_subtitle_words=0,
        subtitle_track=SubtitleTrack(items=[], source="none"),
        subtitle_trust=SubtitleTrust(level="none", reasons=["无字幕"]),
        words_per_minute=0.0,
    )


def _fixture_pure_podcast() -> CleanedVideoBundle:
    """纯口播播客/访谈（无任何视觉/科技线索，desc 故意带 gmail.com 检验 ai 边界匹配）。"""
    meta = RawVideoMeta(
        bvid="BV1Podcast001",
        aid=1007,
        cid=2007,
        title="深夜随谈：聊聊过去一年工作与生活的心态变化",
        desc="纯音频聊天节目，欢迎来信交流：host@gmail.com，也可以看 daily 播客文字版",
        up_name="深夜电台",
        up_uid=10007,
        duration=900,
        pubdate=1700000000,
        tid=21,
        tname="日常",
        tags=["播客", "随谈", "日常", "分享"],
    )
    subs = _make_subtitles(60, chars_each=50, step=14.0)
    return CleanedVideoBundle(
        meta=meta,
        clean_desc=meta.desc,
        timestamps_outline=[
            CleanedOutlineItem(seconds=30.0, title="今年最大的感受", source="desc"),
            CleanedOutlineItem(seconds=420.0, title="如何调整节奏", source="desc"),
        ],
        subtitles=subs,
        pinned_comment=None,
        curated_comments=[],
        high_energy_points=[],
        subtitle_coverage_ratio=0.92,
        has_outline=True,
        total_subtitle_words=3000,
        subtitle_track=SubtitleTrack(
            items=[RawSubtitleItem(0.0, 5.0, "大家好欢迎来到深夜随谈")],
            source="official",
            lang="zh-Hans",
        ),
        subtitle_trust=SubtitleTrust(level="official", reasons=["官方人工字幕"]),
        words_per_minute=200.0,
    )


# ---------------------------------------------------------------------
# 单元测试
# ---------------------------------------------------------------------


def test_frame_plan_curve_parity_and_hygiene():
    print(">>> [测试 1] plan_frame_count 曲线一致性 + 零跨包依赖与零 logging 导入...")
    for dur in (5, 15, 30, 45, 60, 120, 240, 300, 600, 900, 1800, 3600, 5000):
        for text_chars in (0, 100, 500, 2000):
            for has_outline in (False, True):
                for gp in (False, True):
                    got = plan_frame_count(dur, text_chars, has_outline, gp)
                    exp = vision_plan_frame_count(dur, text_chars, has_outline, gp)
                    assert got == exp, f"曲线不一致 ({dur},{text_chars},{has_outline},{gp}): {got} != {exp}"

    profiles_dir = PROJECT_ROOT / "core" / "profiles"
    for py_file in sorted(profiles_dir.glob("*.py")):
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert alias.name != "logging", f"{py_file.name} 禁止 import logging"
                    assert not alias.name.startswith(("core.media", "core.gating", "core.perception")), (
                        f"{py_file.name} 不应跨包依赖 {alias.name}"
                    )
            elif isinstance(node, ast.ImportFrom):
                mod = node.module or ""
                assert mod != "logging", f"{py_file.name} 禁止 from logging import ..."
                assert not mod.startswith(("core.media", "core.gating", "core.perception")), (
                    f"{py_file.name} 不应跨包依赖 {mod}"
                )
    print("  -> 全部曲线点 100% 一致，零跨包依赖，零 logging 导入")


def test_extract_question_timestamps():
    print(">>> [测试 2] 提问时间点提取（多格式/去重/越界过滤/防误触）...")
    q = "请看 01:02:03、2:30、03：15、4分20秒、5分半、第7分钟、第8分、12.5s 和 45秒钟，另外 60fps 500ms 2026年 忽略"
    ts = extract_question_timestamps(q, duration=4000.0)
    assert ts == [3723.0, 150.0, 195.0, 260.0, 330.0, 420.0, 480.0, 12.5, 45.0], ts

    # 去重与超长过滤
    ts_short = extract_question_timestamps("02:30 和 2分30秒 还有 10:00", duration=300.0)
    assert ts_short == [150.0], ts_short

    # 第X分Y秒 应识别为完整分秒，而不是拆成 第X分 + Y秒
    assert extract_question_timestamps("第3分20秒发生了什么？", duration=600.0) == [200.0]
    assert extract_question_timestamps("第2分半左右", duration=600.0) == [150.0]
    assert extract_question_timestamps("") == []
    print("  -> 多格式时间点提取、去重、越界与防误触均通过")


def test_gameplay_scoring_and_real_fixtures():
    print(">>> [测试 3] 游戏实况评分与真实样本修复...")
    b_ba = _fixture_bv14kwc6he9y()
    sc_ba, r_ba = score_gameplay(
        b_ba.meta,
        pinned_text=b_ba.pinned_comment.content if b_ba.pinned_comment else "",
        wpm=b_ba.words_per_minute,
        subtitle_cov=b_ba.subtitle_coverage_ratio,
    )
    assert sc_ba >= 3 and is_gameplay(b_ba.meta, pinned_text=b_ba.pinned_comment.content), (sc_ba, r_ba)

    m_seth = _fixture_bv1mwx()
    sc_seth, r_seth = score_gameplay(m_seth)
    assert sc_seth >= 3 and is_gameplay(m_seth), (sc_seth, r_seth)

    # BV1QU1JzgE1Z：必须判 False，且 base64 配队码不能触发“配队”
    b_limbus = _fixture_bv1qu1jzge1z()
    sc_limbus, r_limbus = score_gameplay(
        b_limbus.meta,
        wpm=b_limbus.words_per_minute,
        subtitle_cov=b_limbus.subtitle_coverage_ratio,
    )
    assert sc_limbus < 0, (sc_limbus, r_limbus)
    assert not any("配队" in r for r in r_limbus), f"配队码未被剥离: {r_limbus}"
    assert not is_gameplay(b_limbus.meta, wpm=311.0, subtitle_cov=0.86)
    assert not is_gameplay(b_limbus.meta)  # 即使不传 wpm 也不应误判

    # BV1KY1tzWEK5：丝之歌预告（tid=17）必须判 False
    b_silk = _fixture_bv1ky1tzwek5()
    sc_silk, r_silk = score_gameplay(b_silk.meta)
    assert sc_silk < 0 and not is_gameplay(b_silk.meta), (sc_silk, r_silk)

    # 高密度口播惩罚测试（无负向词、无明确战斗轴词 -> -2）
    talk_game = RawVideoMeta(
        bvid="BV1GameTalk", aid=1, cid=1, title="聊聊新版本抽卡性价比", desc="",
        up_name="u", up_uid=1, duration=600, pubdate=0, tid=172, tname="手机游戏", tags=["手游"],
    )
    sc_no_wpm, _ = score_gameplay(talk_game, wpm=0.0, subtitle_cov=0.0)
    sc_high_wpm, r_high = score_gameplay(talk_game, wpm=250.0, subtitle_cov=0.8)
    assert sc_no_wpm == 1 and sc_high_wpm == -1, (sc_no_wpm, sc_high_wpm, r_high)

    # 带明确实战轴词时豁免高密度口播惩罚
    combat_talk = RawVideoMeta(
        bvid="BV1CombatTalk", aid=2, cid=2, title="总力战一刀实战解说", desc="",
        up_name="u", up_uid=1, duration=400, pubdate=0, tid=172, tname="手机游戏",
    )
    sc_combat, r_combat = score_gameplay(combat_talk, wpm=260.0, subtitle_cov=0.85)
    assert sc_combat >= 5 and not any("高密度口播" in r for r in r_combat), (sc_combat, r_combat)

    # ASCII 边界安全：PVP实战不应被 pv 误伤；html/install 不应被 tm/ins 误伤
    pvp = RawVideoMeta(
        bvid="BV1PVP", aid=3, cid=3, title="PVP竞技场实战打法", desc="",
        up_name="u", up_uid=1, duration=200, pubdate=0, tid=172, tname="手机游戏",
    )
    sc_pvp, r_pvp = score_gameplay(pvp)
    assert sc_pvp >= 3 and not any("非实机词:pv" in r for r in r_pvp), (sc_pvp, r_pvp)

    tech_html = RawVideoMeta(
        bvid="BV1HTML", aid=4, cid=4, title="HTML5 timestamp install tutorial", desc="",
        up_name="u", up_uid=1, duration=300, pubdate=0, tid=231, tname="计算机技术",
    )
    sc_html, r_html = score_gameplay(tech_html)
    assert sc_html == 0 and not is_gameplay(tech_html), (sc_html, r_html)

    # mode=on / mode=off 覆盖
    assert is_gameplay(b_silk.meta, mode="on") is True
    assert is_gameplay(b_ba.meta, mode="off") is False
    print(f"  -> BV14KWC6hE9y({sc_ba}) / BV1Mwx({sc_seth}) True; BV1QU1({sc_limbus}) / BV1KY1({sc_silk}) False")


def test_classify_and_plan_all_four_categories_and_fixtures():
    print(">>> [测试 4] 四大内容大类全路由与真实样本矩阵验证...")
    # 1. BV14KWC6hE9y -> GAMEPLAY
    p_ba = classify_and_plan(_fixture_bv14kwc6he9y(), hud_max_sheets=5)
    assert p_ba.category == ContentCategory.GAMEPLAY
    assert p_ba.mode == ProcessingMode.VISUAL_MEME
    assert p_ba.stream_purpose == StreamPurpose.SHARP_1080P30
    assert p_ba.need_frames and p_ba.need_hud and p_ba.need_dual_hud
    assert p_ba.hud_max_sheets == 5
    assert p_ba.include_comment_images and p_ba.max_comment_images == 6
    assert p_ba.system_prompt_type == "gameplay"
    assert p_ba.target_frame_count >= 18

    # 2. BV1QU1JzgE1Z -> KNOWLEDGE（即使上游误传 gameplay=True，负向杂谈词也必须否决）
    b_limbus = replace(_fixture_bv1qu1jzge1z(), gameplay=True)
    p_limbus = classify_and_plan(b_limbus)
    assert p_limbus.category == ContentCategory.KNOWLEDGE, p_limbus
    assert p_limbus.mode == ProcessingMode.HYBRID
    assert p_limbus.stream_purpose == StreamPurpose.FAST_720P
    assert p_limbus.need_frames and p_limbus.prefer_videoshot
    assert p_limbus.target_frame_count == 6
    assert not p_limbus.need_hud and not p_limbus.need_dual_hud
    assert p_limbus.system_prompt_type == "knowledge"

    # 3. BV1wZ1sz6ECD (duration=620 > 600s) -> KNOWLEDGE，长知识片升级为 12 帧覆盖全片
    b_sci = _fixture_bv1wz1sz6ecd()
    p_sci = classify_and_plan(b_sci)
    assert p_sci.category == ContentCategory.KNOWLEDGE, p_sci
    assert p_sci.mode == ProcessingMode.HYBRID
    assert p_sci.stream_purpose == StreamPurpose.FAST_720P
    assert p_sci.prefer_videoshot is True
    assert p_sci.target_frame_count == 12, p_sci.target_frame_count
    assert p_sci.include_comment_images is False

    # 4. BV1reW66yEVZ -> KNOWLEDGE（含评论附图）
    b_ai = _fixture_bv1rew66yevz()
    p_ai = classify_and_plan(b_ai)
    assert p_ai.category == ContentCategory.KNOWLEDGE, p_ai
    assert p_ai.mode == ProcessingMode.HYBRID
    assert p_ai.prefer_videoshot is True
    assert p_ai.include_comment_images is True

    # 5. BV1KY1tzWEK5 预告片 -> VISUAL_MEME
    p_silk = classify_and_plan(_fixture_bv1ky1tzwek5())
    assert p_silk.category == ContentCategory.VISUAL_MEME, p_silk
    assert p_silk.mode == ProcessingMode.VISUAL_MEME
    assert p_silk.stream_purpose == StreamPurpose.FAST_720P
    assert p_silk.need_frames and not p_silk.prefer_videoshot
    assert not p_silk.need_hud and not p_silk.need_dual_hud
    assert p_silk.system_prompt_type == "visual_meme"

    # 6. 纯播客 -> SPEECH（0 帧 + AUDIO_ONLY，且 gmail.com 不误触发 ai 线索）
    b_pod = _fixture_pure_podcast()
    assert not has_knowledge_visual_cue(b_pod), "gmail.com/daily 不应误触发 KNOWLEDGE 线索"
    p_pod = classify_and_plan(b_pod)
    assert p_pod.category == ContentCategory.SPEECH, p_pod
    assert p_pod.mode == ProcessingMode.TEXT_OUTLINE
    assert p_pod.stream_purpose == StreamPurpose.AUDIO_ONLY
    assert not p_pod.need_frames and p_pod.target_frame_count == 0
    assert p_pod.system_prompt_type == "speech"

    # 纯播客若带时间点提问 -> 升级为 KNOWLEDGE，提问时间点排在锚点最前
    p_pod_q = classify_and_plan(b_pod, question="03:20 画面里展示的书是什么？")
    assert p_pod_q.category == ContentCategory.KNOWLEDGE
    assert p_pod_q.anchor_timestamps and p_pod_q.anchor_timestamps[0] == 200.0

    # hybrid_enabled=False 时，知识视频回退为 SPEECH
    p_no_hybrid = classify_and_plan(b_sci, hybrid_enabled=False)
    assert p_no_hybrid.category == ContentCategory.SPEECH and not p_no_hybrid.need_frames

    # 7. 剥离 AI 字幕后的知识视频（即使有章节目录）-> VISUAL_MEME！
    b_stripped = replace(
        b_sci,
        subtitles=[],
        total_subtitle_words=0,
        subtitle_coverage_ratio=0.0,
        words_per_minute=0.0,
        subtitle_track=SubtitleTrack(),
        subtitle_trust=SubtitleTrust(level="none", reasons=["已剥离 AI 字幕"]),
    )
    p_stripped = classify_and_plan(b_stripped)
    assert p_stripped.category == ContentCategory.VISUAL_MEME, p_stripped
    assert p_stripped.mode == ProcessingMode.VISUAL_MEME
    assert p_stripped.stream_purpose == StreamPurpose.FAST_720P
    assert p_stripped.need_frames and not p_stripped.prefer_videoshot

    # 8. 锚点优先级：question_ts > high_energy_points > pbp_peaks > official_chapters > timestamps_outline
    anchor_bundle = replace(
        b_sci,
        high_energy_points=[HighEnergyPoint(time_point=120.0, intensity=3.0)],
        pbp_peaks=[HighEnergyPoint(time_point=200.0, intensity=4.0, source="pbp")],
        official_chapters=[CleanedOutlineItem(seconds=50.0, title="官方章", source="official")],
        timestamps_outline=[CleanedOutlineItem(seconds=310.0, title="野生目录", source="wild")],
    )
    anchors = collect_anchor_timestamps(anchor_bundle, question_ts=[450.0])
    assert anchors == [450.0, 120.0, 200.0, 50.0, 310.0], anchors
    print("  -> 全部 4 大类路由、4+真实视频样本、剥离字幕降级与锚点优先级全部通过")


def test_registry_profiles_and_gating_router():
    print(">>> [测试 5] AnalysisProfile 档案注册表、GatingRouter 与 pick_system_prompt...")
    expected = [
        (ContentCategory.SPEECH, SpeechProfile, SPEECH_SYSTEM_PROMPT, "speech"),
        (ContentCategory.KNOWLEDGE, KnowledgeProfile, KNOWLEDGE_SYSTEM_PROMPT, "knowledge"),
        (ContentCategory.GAMEPLAY, GameplayProfile, GAMEPLAY_SYSTEM_PROMPT, "gameplay"),
        (ContentCategory.VISUAL_MEME, VisualMemeProfile, VISUAL_MEME_SYSTEM_PROMPT, "visual_meme"),
    ]
    sample_bundle = _fixture_bv1wz1sz6ecd()
    for cat, cls, prompt_const, prompt_type in expected:
        prof = get_profile(cat)
        assert isinstance(prof, AnalysisProfile) and isinstance(prof, cls)
        assert get_profile(cat.value) is prof
        assert prof.category == cat and prof.system_prompt_type == prompt_type
        assert prof.system_prompt() == prompt_const
        plan = prof.build_plan(sample_bundle)
        assert plan.category == cat
        assert pick_system_prompt(plan) == prompt_const

    router = GatingRouter()
    b_ba = _fixture_bv14kwc6he9y()
    plan_r = router.decide(b_ba, hud_max_sheets=4)
    assert plan_r.category == ContentCategory.GAMEPLAY and plan_r.hud_max_sheets == 4
    assert isinstance(router.profile_for(plan_r), GameplayProfile)

    # 兼容仅设 mode 的轻量 GatingPlan
    assert pick_system_prompt(GatingPlan(mode=ProcessingMode.TEXT_OUTLINE, reason="legacy")) == SPEECH_SYSTEM_PROMPT
    assert pick_system_prompt(GatingPlan(mode=ProcessingMode.HYBRID, reason="legacy")) == KNOWLEDGE_SYSTEM_PROMPT
    print("  -> 4 档案类、注册表、GatingRouter 门面与 pick_system_prompt 均通过")


def test_prompt_dual_hud_comment_board_and_pinned_separation():
    print(">>> [测试 6] dual_hud + comment_board 证据索引、置顶/观众隔离与分P目录...")
    b_ba = _fixture_bv14kwc6he9y()
    pages = [{"page": i, "part": f"P{i}关卡", "duration": 100 + i} for i in range(1, 18)]
    b_ba = replace(b_ba, meta=replace(b_ba.meta, page=3, page_count=17, pages=pages))
    plan = classify_and_plan(b_ba)

    evidence = EvidenceBundle(
        sheets=[
            SheetInfo(index=1, kind="comment_board", cells=5, sheet_no=1, label="UP主置顶练度附图"),
            SheetInfo(index=2, kind="dual_hud", start=0.0, end=120.0, cells=18, interval=2.0, sheet_no=1),
            SheetInfo(index=3, kind="dual_hud", start=122.0, end=240.0, cells=18, interval=2.0, sheet_no=2),
            SheetInfo(index=4, kind="scene", start=10.0, end=230.0, cells=6, sheet_no=1),
        ],
        frame_times=[10.0, 55.0, 100.0, 145.0, 190.0, 230.0],
        hud_interval=2.0,
        sample_note="1080P30 单遍双区采样",
        comment_image_count=5,
    )
    prompt = build_analysis_input(
        b_ba,
        plan,
        question="格里高利二阶段 01:30 的技能顺序是什么？",
        evidence=evidence,
    )

    # 分P目录截断至 15 P 并标出当前 P
    assert "分P目录：" in prompt and "P3[当前] P3关卡" in prompt
    assert "仅展示前 15 P" in prompt and "P16" not in prompt

    # 顶部用户重点提问 & 尾部定向解答
    top_q = prompt.find("【用户重点提问】")
    ev_pos = prompt.find("【图像证据索引")
    bot_q = prompt.find("【定向解答需求】")
    assert 0 < top_q < ev_pos < bot_q, (top_q, ev_pos, bot_q)

    # comment_board 与 dual_hud 索引说明
    for needle in (
        "图 1：UP主置顶/精选评论附图拼板（练度/配装/参数表，请直接读取图中数值",
        "图 2~3：上下双区操作栏时间带",
        "每格上方为顶栏[技能名横幅/BOSS血量/游戏内倒计时]，下方为底栏[完整技能卡/费用]",
        "优先结合顶栏技能名与游戏内倒计时还原操作轴",
        "图 4（场景 1/1）",
    ):
        assert needle in prompt, f"缺少证据索引片段: {needle}"

    # UP主置顶说明（含置顶图数量与关联 BV 号）与评论区观众补充（B 档）严格隔离
    pinned_pos = prompt.find("【UP主置顶说明/官方文字轴】")
    viewer_pos = prompt.find("【评论区观众补充（B 档：非视频事实）】")
    assert 0 < pinned_pos < viewer_pos, (pinned_pos, viewer_pos)
    assert "附带 5 张置顶图片" in prompt
    assert "关联参考视频：BV1gmD8B8EFS" in prompt
    assert "热心抄作业路人" in prompt[viewer_pos:]
    assert "这套平民练度抄完了" in prompt[viewer_pos:]
    print("  -> comment_board / dual_hud / 分P / 顶部提问 / 置顶与观众隔离均通过")


def test_prompt_ai_subtitle_hint_and_sponsor_omission():
    print(">>> [测试 7] AI 字幕错字校正提示与商单广告跳过...")
    b_sci = _fixture_bv1wz1sz6ecd()
    subs = [
        CleanedSubtitleParagraph(0.0, 20.0, "先介绍 USB-C 快充的握手流程。"),
        CleanedSubtitleParagraph(20.0, 40.0, "有请我们的甲方某某加速器，点击置顶链接领券！", is_sponsor=True),
        CleanedSubtitleParagraph(40.0, 55.0, "使用我的专属优惠码立减三十元！", is_sponsor=True),
        CleanedSubtitleParagraph(55.0, 90.0, "回到正题，PD3.1 将功率提升到了 240W。"),
    ]
    b_ai_sub = replace(b_sci, subtitles=subs, total_subtitle_words=500)
    plan = classify_and_plan(b_ai_sub)
    prompt = build_analysis_input(b_ai_sub, plan)

    assert "注：以下为 B 站自动语音识别字幕，可能存在同音或英文音译错字" in prompt
    assert "请优先结合标题、标签与画面文字校正，勿机械照搬明显错字" in prompt
    assert "[已略过片头/中插商单广告]" in prompt
    assert "甲方某某加速器" not in prompt and "专属优惠码" not in prompt
    assert "USB-C 快充的握手流程" in prompt and "240W" in prompt
    # 连续两段商单应合并为单个占位区间
    assert prompt.count("[已略过片头/中插商单广告]") == 1

    # 官方人工字幕不应出现 AI 字幕警告
    b_official = replace(
        b_ai_sub,
        subtitle_track=SubtitleTrack(items=[RawSubtitleItem(0.0, 5.0, "官方字幕")], source="official"),
        subtitle_trust=SubtitleTrust(level="official", reasons=["官方人工字幕"]),
    )
    prompt_off = build_analysis_input(b_official, plan)
    assert "自动语音识别字幕" not in prompt_off

    # 超长字幕（>240 段）按时间均匀抽样且过滤商单
    many_subs = [
        CleanedSubtitleParagraph(i * 10.0, i * 10.0 + 8.0, f"有效段{i}", is_sponsor=(i == 100))
        for i in range(360)
    ]
    prompt_long = build_analysis_input(replace(b_sci, subtitles=many_subs), plan)
    assert "均匀抽样 240 段" in prompt_long
    assert "有效段0" in prompt_long and "有效段358" in prompt_long
    assert "有效段100" not in prompt_long and "[已略过片头/中插商单广告]" in prompt_long
    print("  -> AI 字幕纠错提示、商单跳过合并、超长均匀抽样均通过")


def test_fallback_image_indices_and_subset():
    print(">>> [测试 8] fallback_image_indices 降级策略（comment_board + dual_hud + scene）...")
    # 场景 A：2 张评论拼板 + 5 张双区 HUD + 3 张场景，limit=4 -> 1 拼板 + 2 均匀 HUD + 1 场景
    ev_a = EvidenceBundle(
        sheets=[
            SheetInfo(index=1, kind="comment_board", cells=4, sheet_no=1),
            SheetInfo(index=2, kind="comment_board", cells=1, sheet_no=2),
            SheetInfo(index=3, kind="dual_hud", start=0, end=40, cells=18, interval=2.0, sheet_no=1),
            SheetInfo(index=4, kind="dual_hud", start=42, end=80, cells=18, interval=2.0, sheet_no=2),
            SheetInfo(index=5, kind="dual_hud", start=82, end=120, cells=18, interval=2.0, sheet_no=3),
            SheetInfo(index=6, kind="dual_hud", start=122, end=160, cells=18, interval=2.0, sheet_no=4),
            SheetInfo(index=7, kind="dual_hud", start=162, end=200, cells=18, interval=2.0, sheet_no=5),
            SheetInfo(index=8, kind="scene", start=0, end=70, cells=6, sheet_no=1),
            SheetInfo(index=9, kind="scene", start=70, end=140, cells=6, sheet_no=2),
            SheetInfo(index=10, kind="scene", start=140, end=200, cells=6, sheet_no=3),
        ],
        frame_times=[10.0, 50.0, 100.0, 150.0, 190.0],
        hud_interval=2.0,
        comment_image_count=5,
    )
    picks_a = fallback_image_indices(ev_a, limit=4)
    assert picks_a == [1, 3, 7, 8], f"应保留 1 评论图板 + 首尾双区 HUD + 1 场景，实际 {picks_a}"

    sub_a = ev_a.subset(set(picks_a))
    assert [s.index for s in sub_a.sheets] == [1, 2, 3, 4]
    assert [s.kind for s in sub_a.sheets] == ["comment_board", "dual_hud", "dual_hud", "scene"]
    assert sub_a.comment_image_count == 4

    # 场景 B：无评论图板 + 6 张 HUD + 2 张场景，limit=4 -> [1, 3, 6, 7]
    ev_b = EvidenceBundle(
        sheets=[
            *[SheetInfo(index=i, kind="dual_hud", start=i * 10, end=i * 10 + 10, cells=18, interval=2.0, sheet_no=i) for i in range(1, 7)],
            SheetInfo(index=7, kind="scene", start=0, end=30, cells=6, sheet_no=1),
            SheetInfo(index=8, kind="scene", start=30, end=60, cells=6, sheet_no=2),
        ]
    )
    assert fallback_image_indices(ev_b, limit=4) == [1, 3, 6, 7]

    # 场景 C：知识视频 1 评论图板 + 4 场景，limit=4 -> [1, 2, 3, 4]
    ev_c = EvidenceBundle(
        sheets=[
            SheetInfo(index=1, kind="comment_board", cells=2, sheet_no=1),
            *[SheetInfo(index=i, kind="scene", start=i * 10, end=i * 10 + 10, cells=6, sheet_no=i - 1) for i in range(2, 6)],
        ]
    )
    assert fallback_image_indices(ev_c, limit=4) == [1, 2, 3, 4]

    # 场景 D：总张数不超过 limit 时全部保留；None 时返回 1..limit
    assert fallback_image_indices(ev_c, limit=10) == [1, 2, 3, 4, 5]
    assert fallback_image_indices(None, limit=3) == [1, 2, 3]
    print("  -> 降级选图在 comment_board / dual_hud / scene 组合下均准确")


def test_delivery_instruction_styles_and_tools():
    print(">>> [测试 9] build_delivery_instruction 交付风格与三工具显式提示...")
    for style, marker in (
        ("tool", "客观结构化分析报告"),
        ("persona", "人设"),
        ("brief", "3~5"),
    ):
        msg = build_delivery_instruction(
            style,
            '测试"标题"',
            "## 📌 核心概览\n测试摘要",
            question="01:20 的参数是多少？",
            has_uncertain=True,
            has_frames=True,
            has_transcript=True,
        )
        assert marker in msg, (style, msg)
        assert "测试“标题”" in msg
        assert "bilibili_frame" in msg
        assert "bilibili_transcript" in msg
        assert "bilibili_up" in msg

    # 无不确定项且无提问时也保留三工具复核提示
    calm = build_delivery_instruction("tool", "普通视频", "摘要内容")
    assert "bilibili_frame" in calm and "bilibili_transcript" in calm and "bilibili_up" in calm
    print("  -> tool / persona / brief 三种交付风格与三工具提示全部通过")


def run_all_tests():
    print("=" * 56)
    print("开始执行 v2.0 profiles 分类/档案/Prompt 离线单测...")
    print("=" * 56)
    test_frame_plan_curve_parity_and_hygiene()
    test_extract_question_timestamps()
    test_gameplay_scoring_and_real_fixtures()
    test_classify_and_plan_all_four_categories_and_fixtures()
    test_registry_profiles_and_gating_router()
    test_prompt_dual_hud_comment_board_and_pinned_separation()
    test_prompt_ai_subtitle_hint_and_sponsor_omission()
    test_fallback_image_indices_and_subset()
    test_delivery_instruction_styles_and_tools()
    print("=" * 56)
    print("[PASS] All v2.0 profile tests passed successfully!")
    print("=" * 56)


if __name__ == "__main__":
    run_all_tests()
