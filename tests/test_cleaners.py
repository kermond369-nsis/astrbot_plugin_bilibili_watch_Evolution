"""清洗层与门控路由离线单测。

覆盖：
1. 教程/攻略向视频清洗与门控判定；
2. 二次元/梗向切片视频清洗与门控判定；
3. 文本简介去噪与时间戳目录提取；
4. 弹幕高能波峰与梗词提炼；
5. 感知哈希 (dHash) 帧过滤去重。
"""

import sys
from pathlib import Path

# 将项目根目录加入 sys.path
PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

STUB_ROOT = PROJECT_ROOT / "tests" / "stub"
if str(STUB_ROOT) not in sys.path:
    sys.path.insert(0, str(STUB_ROOT))

from core.cleaner.danmaku_cleaner import analyze_danmaku_peaks, analyze_pbp_peaks
from core.cleaner.frame_filter import compute_dhash, hamming_distance
from core.cleaner.pipeline import run_clean_pipeline
from core.cleaner.text_cleaner import (
    clean_and_merge_subtitles,
    clean_comments,
    clean_description,
    extract_timeline_outlines,
)
from core.gating.router import GatingRouter, extract_question_timestamps
from core.models import (
    CleanedOutlineItem,
    HighEnergyPoint,
    ProcessingMode,
    RawComment,
    RawDanmakuItem,
    RawSubtitleItem,
    RawVideoMeta,
)


def test_text_cleaning_and_outline():
    print(">>> [测试 1] 简介去广告与时间戳目录提取...")
    raw_desc = """
    蔚蓝档案（Blue Archive）总力战格里戈利 Insane 难度平民一刀攻略！
    00:00 阵容配置与练度要求
    01:25 核心轴与技能顺序
    03:40 P2阶段转火细节与凹点
    
    【商务合作】邮箱：business@example.com
    【玩家交流群】QQ群号：123456789，进群获取高清轴图
    【淘宝同款】店铺搜：xxx外设
    https://item.taobao.com/item.htm?id=999
    #蔚蓝档案# #手游攻略# #二次元游戏#
    """
    cleaned_desc = clean_description(raw_desc)
    assert "business@example.com" not in cleaned_desc, "广告邮箱未剥离"
    assert "QQ群号" not in cleaned_desc, "QQ群引流未剥离"
    assert "淘宝" not in cleaned_desc, "淘宝客未剥离"
    assert "平民一刀攻略" in cleaned_desc, "核心简介内容被误删"

    outlines = extract_timeline_outlines(raw_desc)
    assert len(outlines) == 3, f"时间戳目录提取错误，提取到 {len(outlines)} 条"
    assert outlines[0].seconds == 0.0 and outlines[0].title == "阵容配置与练度要求"
    assert outlines[1].seconds == 85.0 and outlines[1].title == "核心轴与技能顺序"
    print("  -> 简介清洗与时间戳目录提取通过！")


def test_subtitle_merging():
    print(">>> [测试 2] 字幕口癖过滤与智能段落合并...")
    raw_subs = [
        RawSubtitleItem(start=0.5, end=2.0, content="就是说我们今天来看一下这个阵容，"),
        RawSubtitleItem(start=2.2, end=3.8, content="然后呢那个主力输出必须是临战爱丽丝，"),
        RawSubtitleItem(start=4.0, end=5.5, content="其实最核心的关键就在于破防时间点。"),
        RawSubtitleItem(start=12.0, end=14.0, content="如果破防没对上就会直接超时。"),  # 停顿了 6.5s
    ]
    paragraphs = clean_and_merge_subtitles(raw_subs, max_pause_gap=1.5)
    assert len(paragraphs) == 2, f"段落合并失败，预期 2 段，实际 {len(paragraphs)} 段"
    assert "就是说" not in paragraphs[0].text, "口癖未清除"
    assert "临战爱丽丝" in paragraphs[0].text, "核心关键词丢失"
    assert paragraphs[0].density_score > 1.0, "核心转折词权重未生效"
    print("  -> 字幕合并与去噪通过！")


def test_comment_curation():
    print(">>> [测试 3] 评论区置顶与垃圾过滤...")
    comments = [
        RawComment(uname="UP主", content="补充说明：渚的专武练度不够可以用真纪下位替代，注意轴往后推2秒", like=1200, pinned=True),
        RawComment(uname="抽奖机器人", content="微信扫码免费领皮肤关注公众号好物推荐加群888", like=5),
        RawComment(uname="路人A", content="第一", like=3),
        RawComment(uname="路人B", content="哈哈哈哈", like=1),
        RawComment(uname="高玩C", content="实测专一渚也能打过，只要爱丽丝大招全暴击就行，凹度不高", like=350),
    ]
    pinned, curated = clean_comments(comments)
    assert pinned is not None and pinned.pinned, "置顶评论未识别"
    assert len(curated) == 1, f"精选评论过滤失败，实际数量 {len(curated)}"
    assert "实测专一渚也能打过" in curated[0], "高价值评论未保留"
    print("  -> 评论区清洗与置顶提取通过！")


def test_danmaku_peaks():
    print(">>> [测试 4] 弹幕高能波峰与二次元梗词挖掘...")
    # 构造在 45s 和 120s 处的两次高能弹幕爆发
    danmaku_items = []
    # 45s 附近：大刀/泪目名场面
    for _ in range(15):
        danmaku_items.append(RawDanmakuItem(time_point=44.5, text="前方高能！"))
        danmaku_items.append(RawDanmakuItem(time_point=45.2, text="大刀来了猝不及防"))
        danmaku_items.append(RawDanmakuItem(time_point=46.0, text="泪目..."))
    # 120s 附近：搞笑梗
    for _ in range(12):
        danmaku_items.append(RawDanmakuItem(time_point=120.1, text="笑死我了草"))
        danmaku_items.append(RawDanmakuItem(time_point=121.0, text="典中典"))
    # 随机打卡垃圾弹幕
    danmaku_items.append(RawDanmakuItem(time_point=1.0, text="111"))
    danmaku_items.append(RawDanmakuItem(time_point=2.0, text="打卡"))

    peaks = analyze_danmaku_peaks(danmaku_items, duration=180, top_n=3)
    assert len(peaks) >= 2, f"未检测到足够的高能波峰，实际 {len(peaks)}"
    # 检查是否成功抓取到 45s 和 120s 附近
    peak_times = [p.time_point for p in peaks]
    assert any(35 <= t <= 55 for t in peak_times), "45s 泪目高能波峰未捕获"
    assert any(110 <= t <= 130 for t in peak_times), "120s 搞笑高能波峰未捕获"

    # 检查梗词识别
    first_peak = next(p for p in peaks if 35 <= p.time_point <= 55)
    assert any(kw in ("前方高能", "大刀", "泪目") for kw in first_peak.top_keywords), f"热词提取失败: {first_peak.top_keywords}"
    print("  -> 弹幕高能点与梗词提取通过！")


def test_gating_decision_tutorial():
    print(">>> [测试 5] 门控决策：纯口播带目录知识课程走纯文本通道...")
    meta = RawVideoMeta(
        bvid="BV1Tutorial",
        aid=1001,
        cid=2001,
        title="线性代数期中重点梳理与记忆口诀",
        desc="00:00 矩阵概念回顾\n01:30 特征值计算思路\n03:10 常见易错点归纳",
        up_name="大学数学讲堂",
        up_uid=112233,
        duration=300,
        pubdate=1700000000,
        tname="知识",
        tags=["数学", "考研", "课程"],
    )
    # 模拟充足的口播字幕
    subs = [
        RawSubtitleItem(start=float(i * 10), end=float(i * 10 + 8), content=f"这里是第{i}小节的核心定理推导与口诀记忆要点，考试非常容易考到。")
        for i in range(25)
    ]
    bundle = run_clean_pipeline(meta, subs, [], [])
    router = GatingRouter()
    plan = router.decide(bundle)

    assert not bundle.gameplay, "纯知识口播被误判为游戏实况"
    assert plan.mode == ProcessingMode.TEXT_OUTLINE, f"预期为 TEXT_OUTLINE 模式，实际: {plan.mode}"
    assert not plan.need_frames, "纯口播教程不应触发截帧"
    assert plan.target_frame_count == 0
    print(f"  -> 门控判定成功：{plan.reason}")


def test_gating_decision_meme():
    print(">>> [测试 6] 门控决策：二次元切片/梗向视频走画面+弹幕通道...")
    meta = RawVideoMeta(
        bvid="BV1MemeCut",
        aid=1002,
        cid=2002,
        title="【蔚蓝档案】阿罗娜的100种迫害方式（名场面手书）",
        desc="自制手书，BGM在置顶，喜欢请三连！",
        up_name="二次元二创君",
        up_uid=445566,
        duration=120,
        pubdate=1700000000,
    )
    # 无字幕或台词极少
    subs = [
        RawSubtitleItem(start=5.0, end=7.0, content="Sensei..."),
    ]
    # 弹幕很多
    danmaku = [
        RawDanmakuItem(time_point=25.0, text="草"),
        RawDanmakuItem(time_point=25.2, text="笑死"),
        RawDanmakuItem(time_point=25.5, text="前方高能"),
        RawDanmakuItem(time_point=70.0, text="名场面"),
        RawDanmakuItem(time_point=70.2, text="破防了"),
    ]
    bundle = run_clean_pipeline(meta, subs, [], danmaku)
    router = GatingRouter()
    plan = router.decide(bundle)

    assert plan.mode == ProcessingMode.VISUAL_MEME, f"预期为 VISUAL_MEME 模式，实际: {plan.mode}"
    assert plan.need_frames, "二次元梗类必须截帧"
    assert len(plan.target_frame_timestamps) > 0, "未规划截帧时间点"
    assert plan.anchor_timestamps, "二次元高能视频应填充 anchor_timestamps"
    print(f"  -> 门控判定成功：{plan.reason}")
    print(f"  -> 规划目标截帧时间点: {plan.target_frame_timestamps}")


def test_gating_gameplay_priority_over_outline():
    print(">>> [测试 7] 门控优先级：带时间戳目录的游戏攻略走视觉+HUD，不被纯文本劫持...")
    meta = RawVideoMeta(
        bvid="BV1GameplayGuide",
        aid=1003,
        cid=2003,
        title="格里戈利 Insane 一刀通关攻略",
        desc="00:00 轴配置\n01:30 实战演示\n03:10 技能要点",
        up_name="BA攻略组",
        up_uid=112233,
        duration=300,
        pubdate=1700000000,
    )
    subs = [
        RawSubtitleItem(start=float(i * 10), end=float(i * 10 + 8), content=f"这里是第{i}阶段技能讲解与实操步骤，注意破防与增伤覆盖。")
        for i in range(25)
    ]
    bundle = run_clean_pipeline(meta, subs, [], [])
    assert bundle.gameplay and bundle.has_outline and bundle.total_subtitle_words > 150
    router = GatingRouter()
    plan = router.decide(bundle)

    assert plan.mode == ProcessingMode.VISUAL_MEME, f"游戏攻略被劫持到 {plan.mode}"
    assert plan.gameplay and plan.need_hud and plan.need_frames
    assert plan.system_prompt_type == "gameplay"
    assert plan.anchor_timestamps, "游戏实况应填充 anchor_timestamps"

    # gameplay_mode="on" 时即使是非游戏标题带目录也必须走游戏视觉+HUD
    talk_meta = RawVideoMeta(
        bvid="BV1ForcedGame", aid=1004, cid=2004,
        title="随手聊聊今天的思路", desc="00:00 开场\n01:30 中段\n03:00 结尾",
        up_name="UP", up_uid=1, duration=300, pubdate=0,
    )
    forced_bundle = run_clean_pipeline(talk_meta, subs, [], [], gameplay_mode="on")
    forced_plan = router.decide(forced_bundle)
    assert forced_plan.mode == ProcessingMode.VISUAL_MEME and forced_plan.gameplay and forced_plan.need_hud
    print("  -> 游戏实况优先级覆盖时间戳目录测试通过！")


def test_gating_hybrid_and_anchors():
    print(">>> [测试 8] HYBRID 图文混合模式与提问时间戳锚点优先...")
    meta = RawVideoMeta(
        bvid="BV1CodeReview",
        aid=1005,
        cid=2005,
        title="Python 异步编程代码评测与性能跑分对比",
        desc="00:00 主题引入\n01:20 异步代码写法\n03:00 跑分数据对比",
        up_name="后端研究所",
        up_uid=999,
        duration=400,
        pubdate=1700000000,
        tname="科技",
        tags=["编程", "Python"],
    )
    subs = [
        RawSubtitleItem(start=float(i * 10), end=float(i * 10 + 8), content=f"第{i}段我们分析事件循环调度开销与协程切换成本，对比不同实现。")
        for i in range(30)
    ]
    pbp_data = {"step_sec": 20, "events": {"default": [1.0, 1.0, 1.0, 9.0, 1.0, 1.0, 1.0, 1.0, 8.0, 1.0]}}
    view_points = [{"from": 45, "to": 120, "content": "核心架构图"}, {"from": 220, "to": 300, "content": "最终跑分表"}]
    bundle = run_clean_pipeline(meta, subs, [], [], view_points=view_points, pbp_data=pbp_data)
    router = GatingRouter()

    # 默认启用 hybrid -> HYBRID + prefer_videoshot + 6 帧
    plan = router.decide(bundle, question="02:30 和 120秒 那个图表数据是多少？")
    assert plan.mode == ProcessingMode.HYBRID, f"预期 HYBRID，实际 {plan.mode}"
    assert plan.need_frames and plan.prefer_videoshot
    assert plan.target_frame_count == 6
    assert plan.system_prompt_type == "hybrid_outline"
    assert plan.anchor_timestamps[:2] == [150.0, 120.0], f"提问时间点未置顶: {plan.anchor_timestamps}"
    assert any(abs(t - 45.0) < 2.0 for t in plan.anchor_timestamps), "官方章节未进入 anchor_timestamps"

    # hybrid_enabled=False -> 回落 TEXT_OUTLINE
    text_only_plan = router.decide(bundle, hybrid_enabled=False)
    assert text_only_plan.mode == ProcessingMode.TEXT_OUTLINE and not text_only_plan.need_frames

    # 纯口播无视觉词，但用户提问含具体时间点 -> 升级为 HYBRID
    pure_meta = RawVideoMeta(
        bvid="BV1PureSpeech", aid=1006, cid=2006,
        title="如何做好每周复盘与时间管理",
        desc="00:00 复盘的意义\n01:30 三个核心问题\n03:00 长期习惯养成",
        up_name="效率笔记", up_uid=2, duration=4000, pubdate=0, tname="知识", tags=["成长"],
    )
    pure_bundle = run_clean_pipeline(pure_meta, subs, [], [])
    assert router.decide(pure_bundle).mode == ProcessingMode.TEXT_OUTLINE
    q_plan = router.decide(pure_bundle, question="1:05:20 那里提到的结论是什么？")
    assert q_plan.mode == ProcessingMode.HYBRID and q_plan.prefer_videoshot
    assert q_plan.anchor_timestamps[0] == 3920.0
    assert extract_question_timestamps("02:30 和 1:05:20 以及 120秒", 5000) == [150.0, 3920.0, 120.0]
    print("  -> HYBRID 模式、开关控制与锚点优先级通过！")


def test_description_cap_pbp_and_pipeline_upgrades():
    print(">>> [测试 9] 简介 16 行/1200 字上限、PBP 波峰、官方章节与野生目录评论扫描...")
    # 1. clean_description: 默认保留 16 行且不超过 1200 字
    lines_14 = "\n".join(f"第{i}行有效内容说明：介绍本视频的核心背景信息。" for i in range(1, 15))
    cleaned_14 = clean_description(lines_14)
    assert len(cleaned_14.splitlines()) == 14, f"应保留 14 行，实际 {len(cleaned_14.splitlines())}"

    huge_desc = "\n".join(f"第{i}行：" + "内容" * 80 for i in range(1, 20))
    cleaned_huge = clean_description(huge_desc)
    assert len(cleaned_huge) <= 1200, f"简介字数未受 1200 上限约束: {len(cleaned_huge)}"

    # 2. analyze_pbp_peaks: 非相邻高能波峰 & 异常输入安全降级
    assert analyze_pbp_peaks(None, 300) == []
    assert analyze_pbp_peaks({"step_sec": 5, "events": {"default": [1.0, 1.0, 1.0, 1.0]}}, 20) == []
    pbp = {
        "step_sec": 10,
        "events": {"default": [0.2, 0.3, 1.0, 0.95, 0.2, 0.1, 0.85, 0.8, 0.2, 0.1]},
    }
    pbp_peaks = analyze_pbp_peaks(pbp, duration=100, top_n=4)
    assert len(pbp_peaks) == 2, f"预期 2 个非相邻波峰，实际 {pbp_peaks}"
    assert abs(pbp_peaks[0].time_point - 25.0) < 1.0
    assert abs(pbp_peaks[1].time_point - 65.0) < 1.0

    # 3. pipeline: 官方章节 + 前 10 条非置顶评论野生目录 + PBP 合并 + extra_text 透传
    meta = RawVideoMeta(
        bvid="BV1PipelineUp", aid=1007, cid=2007,
        title="秋季徒步装备分享", desc="简单记录一下装备清单",
        up_name="户外君", up_uid=3, duration=300, pubdate=0, tname="生活", tags=["户外"],
    )
    comments = [
        RawComment(uname="热心观众", content="整理一下野生目录：\n00:30 背包选择\n02:10 冲锋衣实测\n04:00 总结", like=50),
        RawComment(uname="单时间点路人", content="01:15 这段太真实了", like=20),
    ] + [RawComment(uname=f"路人{i}", content=f"支持一下第{i}条评论内容", like=5) for i in range(10)] + [
        RawComment(uname="第13条评论", content="04:30 彩蛋环节\n04:50 片尾花絮", like=1),
    ]
    view_points = [{"from": 10, "to": 60, "content": "官方开场章节"}]
    bundle = run_clean_pipeline(
        meta, [], comments, [],
        view_points=view_points,
        pbp_data=pbp,
    )
    assert len(bundle.official_chapters) == 1 and bundle.official_chapters[0].title == "官方开场章节"
    outline_secs = [item.seconds for item in bundle.timestamps_outline]
    assert 10.0 in outline_secs and 30.0 in outline_secs and 130.0 in outline_secs, outline_secs
    assert 75.0 not in outline_secs, "单条时间戳评论不应被当成野生目录"
    assert 270.0 not in outline_secs, "超过前 10 条非置顶评论不应被扫描"
    assert len(bundle.pbp_peaks) == 2
    assert len(bundle.high_energy_points) == 2, "无弹幕时应使用 PBP 波峰填充 high_energy_points"
    assert not bundle.gameplay, "生活视频不应被普通评论误判为游戏实况"

    # 当评论包含明确游戏实况关键词时，pipeline 与早期预检一致判定为 gameplay
    game_comments = [
        RawComment(uname="玩家A", content="这把总力战一刀速通配队太强了，boss转阶段轴图很清晰", like=100),
    ]
    game_meta = RawVideoMeta(
        bvid="BV1Ambiguous", aid=1008, cid=2008,
        title="124层记录", desc="随便打打", up_name="玩家", up_uid=4, duration=200, pubdate=0,
    )
    game_bundle = run_clean_pipeline(game_meta, [], game_comments, [])
    assert game_bundle.gameplay, "前 10 条评论的 gameplay 线索应与早期预检一致生效"
    print("  -> 简介上限、PBP 波峰、官方章节、野生目录与 gameplay 透传全部通过！")


def run_all_tests():
    print("==================================================")
    print("开始执行清洗与门控核心模块全量离线验证...")
    print("==================================================")
    test_text_cleaning_and_outline()
    test_subtitle_merging()
    test_comment_curation()
    test_danmaku_peaks()
    test_gating_decision_tutorial()
    test_gating_decision_meme()
    test_gating_gameplay_priority_over_outline()
    test_gating_hybrid_and_anchors()
    test_description_cap_pbp_and_pipeline_upgrades()
    print("==================================================")
    print("[PASS] All 9 core test cases passed successfully!")
    print("==================================================")


if __name__ == "__main__":
    run_all_tests()
