"""可视化设置页后端（字段规格 / 校验 / 缓存）的离线单测。

不依赖 AstrBot 运行时：只测纯函数与文件操作。
"""

import ast
import json
import os
import sys
import tempfile
from dataclasses import fields as dataclass_fields
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

STUB_ROOT = PROJECT_ROOT / "tests" / "stub"
if str(STUB_ROOT) not in sys.path:
    sys.path.insert(0, str(STUB_ROOT))

from core.config import AppConfig
from core.web.cache import cleanup_cache, summarize_cache
from core.web.spec import (
    ALL_FIELDS,
    FIELD_MAP,
    GROUPS,
    apply_defaults,
    mask_tail,
    public_values,
    spec_payload,
    validate_values,
)


def test_spec_matches_schema():
    print(">>> [测试 1] 页面字段规格 / _conf_schema.json / config.example.json / AppConfig 一致...")
    schema = json.loads((PROJECT_ROOT / "_conf_schema.json").read_text(encoding="utf-8"))
    example = json.loads((PROJECT_ROOT / "config.example.json").read_text(encoding="utf-8"))
    cfg_keys = {f.name for f in dataclass_fields(AppConfig)}
    spec_keys = set(FIELD_MAP)
    assert spec_keys == set(schema), (
        f"页面与 schema 漂移：缺少 {sorted(set(schema) - spec_keys)}，多余 {sorted(spec_keys - set(schema))}"
    )
    assert set(example) == set(schema), (
        f"config.example.json 与 schema 漂移：缺少 {sorted(set(schema) - set(example))}，多余 {sorted(set(example) - set(schema))}"
    )
    assert cfg_keys == set(schema), (
        f"AppConfig 与 schema 漂移：缺少 {sorted(set(schema) - cfg_keys)}，多余 {sorted(cfg_keys - set(schema))}"
    )
    default_cfg = AppConfig()
    for key, item in schema.items():
        field = FIELD_MAP[key]
        expected_kind = {
            "bool": "bool",
            "int": "int",
            "string": "string" if "secret" not in item else "secret",
            "text": "text",
            "select": "select",
        }[item["type"]]
        # 本项目的 string + options 就是下拉框；长文本在页面上用 textarea 渲染
        if item["type"] == "string" and item.get("options"):
            expected_kind = "select"
        if key == "ack_template":
            expected_kind = "text"
        assert field.kind == expected_kind, f"{key}: spec={field.kind} schema={item['type']}"
        if field.kind == "select":
            spec_options = [value for value, _ in field.options]
            assert set(spec_options) == set(item.get("options") or []), f"{key} 选项不一致"
        if field.kind in ("bool", "int", "string", "text", "select"):
            assert field.default == item.get("default"), f"{key} 默认值不一致: {field.default} vs {item.get('default')}"
        assert getattr(default_cfg, key) == item.get("default"), f"{key} AppConfig 默认值不一致"
        assert example[key] == item.get("default"), f"{key} config.example.json 默认值不一致"

    # 校验 4 个新字段的分组与约束
    group_map = {g.id: {f.key: f for f in g.fields} for g in GROUPS}
    assert "delivery_style" in group_map["interaction"]
    assert group_map["interaction"]["delivery_style"].options == (
        ("tool", "客观结构化报告"),
        ("persona", "跟随主模型人设"),
        ("brief", "极简要点速览"),
    )
    assert "send_keyframe_image" in group_map["interaction"]
    assert group_map["interaction"]["send_keyframe_image"].default is False
    assert "hybrid_visual_enabled" in group_map["evidence"]
    assert group_map["evidence"]["hybrid_visual_enabled"].default is True
    assert "video_cache_ttl_minutes" in group_map["cache"]
    ttl_field = group_map["cache"]["video_cache_ttl_minutes"]
    assert (ttl_field.default, ttl_field.min_value, ttl_field.max_value, ttl_field.unit) == (30, 0, 1440, "分钟")
    print(f"  -> {len(spec_keys)} 个字段在 4 处定义全部对齐")


def test_validation():
    print(">>> [测试 2] 白名单校验与类型转换...")
    values, errors = validate_values({"unknown_key": 1})
    assert errors and not values, "未知键应被拒绝"

    values, errors = validate_values({"user_daily_quota": "30"}, {"user_daily_quota": 20})
    assert not errors and values["user_daily_quota"] == 30

    values, errors = validate_values({"user_daily_quota": 99999})
    assert errors and "user_daily_quota" not in values, "越界应被拒绝"

    values, errors = validate_values({"quota_exempt_admins": "false"}, {"quota_exempt_admins": True})
    assert not errors and values["quota_exempt_admins"] is False

    values, errors = validate_values({"asr_provider": "openai"})
    assert errors, "非法枚举应被拒绝"

    values, errors = validate_values({"mimo_api_key": ""}, {"mimo_api_key": "sk-old"})
    assert not errors and values == {}, "空密钥应表示保持原值"

    values, errors = validate_values({"mimo_api_key": "__clear__"})
    assert not errors and values == {"mimo_api_key": ""}, "清除密钥失败"

    values, errors = validate_values({"mimo_api_key": "sk-new"})
    assert not errors and values["mimo_api_key"] == "sk-new"

    values, errors = validate_values({"ack_template": "  "})
    assert errors and "ack_template" not in values, "空白模板应被拒绝"

    # 4 个新字段校验
    values, errors = validate_values({"delivery_style": "persona"}, {"delivery_style": "tool"})
    assert not errors and values == {"delivery_style": "persona"}
    values, errors = validate_values({"delivery_style": "brief"}, {"delivery_style": "tool"})
    assert not errors and values == {"delivery_style": "brief"}
    values, errors = validate_values({"delivery_style": "unknown"})
    assert errors and not values, "非法交付风格应被拒绝"

    values, errors = validate_values({"hybrid_visual_enabled": "false"}, {"hybrid_visual_enabled": True})
    assert not errors and values == {"hybrid_visual_enabled": False}

    values, errors = validate_values({"send_keyframe_image": "true"}, {"send_keyframe_image": False})
    assert not errors and values == {"send_keyframe_image": True}

    values, errors = validate_values({"video_cache_ttl_minutes": 0}, {"video_cache_ttl_minutes": 30})
    assert not errors and values == {"video_cache_ttl_minutes": 0}
    values, errors = validate_values({"video_cache_ttl_minutes": 1440}, {"video_cache_ttl_minutes": 30})
    assert not errors and values == {"video_cache_ttl_minutes": 1440}
    values, errors = validate_values({"video_cache_ttl_minutes": -1})
    assert errors and not values, "负缓存时长应被拒绝"
    values, errors = validate_values({"video_cache_ttl_minutes": 1441})
    assert errors and not values, "超上限缓存时长应被拒绝"
    print("  -> 未知键/越界/枚举/密钥保留与清除/新字段校验均正确")


def test_public_values_and_defaults():
    print(">>> [测试 3] 密钥脱敏与恢复默认...")
    current = {
        "mimo_api_key": "sk-secret",
        "sessdata": "",
        "user_daily_quota": 5,
        "ack_enabled": False,
        "gameplay_mode": "on",
    }
    values, secrets = public_values(current)
    assert "mimo_api_key" not in values and "sessdata" not in values
    assert secrets["mimo_api_key"] is True and secrets["sessdata"] is False
    assert values["user_daily_quota"] == 5

    defaults = apply_defaults(current)
    assert "mimo_api_key" not in defaults, "恢复默认不应清空密钥"
    assert "sessdata" not in defaults
    assert defaults["user_daily_quota"] == 20

    only = apply_defaults(current, ["ack_enabled"])
    assert only == {"ack_enabled": True}
    assert mask_tail("abcdef123456") == "****3456"
    assert mask_tail("") == ""
    print("  -> 脱敏、默认值跳过密钥均正确")


def test_cache_summary_and_cleanup():
    print(">>> [测试 4] 缓存统计与安全清理...")
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        (root / "frames" / "BV1").mkdir(parents=True)
        (root / "frames" / "BV1" / "a.jpg").write_bytes(b"x" * 100)
        (root / "frames" / "BV1" / "b.jpg").write_bytes(b"x" * 50)
        (root / "transcripts").mkdir()
        (root / "transcripts" / "BV1.json").write_text("{}", encoding="utf-8")
        (root / "credentials.json").write_text("{}", encoding="utf-8")
        outside = root.parent / "outside_secret.txt"
        outside.write_text("keep", encoding="utf-8")

        summary = summarize_cache(root)
        assert summary["total_bytes"] == 150 + 2
        assert summary["frame_videos"] == 1
        assert summary["transcript_count"] == 1

        result = cleanup_cache(root, "transcripts")
        assert result["removed_files"] == 1
        assert not (root / "transcripts").exists()
        assert (root / "frames" / "BV1" / "a.jpg").exists(), "误删截图"
        assert (root / "credentials.json").exists(), "误删凭据"

        result = cleanup_cache(root, "all")
        assert result["removed_files"] >= 2
        assert not (root / "frames").exists()
        assert (root / "credentials.json").exists(), "all 清理误删凭据"
        assert outside.exists()

        try:
            cleanup_cache(root, "../..")
        except ValueError:
            pass
        else:
            raise AssertionError("非法 target 应被拒绝")
    print("  -> 统计/分类清理/凭据保护/非法 target 均正确")


def test_spec_payload_shape():
    print(">>> [测试 5] 分组与字段序列化...")
    payload = spec_payload()
    assert len(payload) == 6, len(payload)
    keys = [field["key"] for group in payload for field in group["fields"]]
    assert len(keys) == len(ALL_FIELDS)
    assert all("label" in field and "kind" in field for group in payload for field in group["fields"])
    print(f"  -> {len(payload)} 组 / {len(keys)} 字段")


def test_app_config_load_and_respect_empty():
    print(">>> [测试 6] AppConfig.load 新字段与 respect_empty_keys 语义...")
    saved_env = {k: os.environ.get(k) for k in ("VISION_PROVIDER_ID", "MIMO_API_KEY")}
    try:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "config.json").write_text(
                json.dumps(
                    {
                        "vision_provider_id": "file/vision",
                        "mimo_api_key": "sk-file",
                        "delivery_style": "brief",
                        "hybrid_visual_enabled": False,
                        "video_cache_ttl_minutes": 45,
                        "send_keyframe_image": True,
                    }
                ),
                encoding="utf-8",
            )
            os.environ["VISION_PROVIDER_ID"] = "env/vision"
            os.environ["MIMO_API_KEY"] = "sk-env"

            # (a) 未触碰的空串仍回退到环境变量 / config.json
            cfg = AppConfig.load(
                root,
                {"vision_provider_id": "", "mimo_api_key": ""},
            )
            assert cfg.vision_provider_id == "env/vision"
            assert cfg.mimo_api_key == "sk-env"
            assert cfg.delivery_style == "brief"
            assert cfg.hybrid_visual_enabled is False
            assert cfg.video_cache_ttl_minutes == 45
            assert cfg.send_keyframe_image is True

            # (b) respect_empty_keys 命中且键在 astrbot_config 中时，显式清空覆盖 env 与 config.json
            cfg_cleared = AppConfig.load(
                root,
                {"vision_provider_id": "", "mimo_api_key": ""},
                respect_empty_keys={"vision_provider_id", "mimo_api_key"},
            )
            assert cfg_cleared.vision_provider_id == ""
            assert cfg_cleared.mimo_api_key == ""

            # (c) 键在 respect_empty_keys 中但未出现在 astrbot_config 时，不强行清空
            cfg_partial = AppConfig.load(
                root,
                {"vision_provider_id": ""},
                respect_empty_keys={"vision_provider_id", "mimo_api_key"},
            )
            assert cfg_partial.vision_provider_id == ""
            assert cfg_partial.mimo_api_key == "sk-env"

            # (d) 无 env 时，未触碰 "" 回退到 config.json；respect_empty_keys 可显式清空 config.json 值
            os.environ.pop("VISION_PROVIDER_ID", None)
            os.environ.pop("MIMO_API_KEY", None)
            cfg_file = AppConfig.load(root, {"vision_provider_id": "", "mimo_api_key": ""})
            assert cfg_file.vision_provider_id == "file/vision"
            assert cfg_file.mimo_api_key == "sk-file"
            cfg_file_cleared = AppConfig.load(
                root,
                {"vision_provider_id": "", "mimo_api_key": ""},
                respect_empty_keys={"vision_provider_id", "mimo_api_key"},
            )
            assert cfg_file_cleared.vision_provider_id == ""
            assert cfg_file_cleared.mimo_api_key == ""

            # (e) 非法 delivery_style 安全回退 tool
            cfg_bad_style = AppConfig.load(root, {"delivery_style": "invalid"})
            assert cfg_bad_style.delivery_style == "tool"
    finally:
        for k, v in saved_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
    print("  -> 默认回退 / respect_empty_keys 显式清空 / 新字段解析均正确")


def test_web_no_builtin_logging():
    print(">>> [测试 7] 检查 core/web/* 与 tests/test_web.py 零内置 logging 导入...")
    web_files = [
        PROJECT_ROOT / "core/web/__init__.py",
        PROJECT_ROOT / "core/web/api.py",
        PROJECT_ROOT / "core/web/cache.py",
        PROJECT_ROOT / "core/web/http.py",
        PROJECT_ROOT / "core/web/spec.py",
        Path(__file__).resolve(),
    ]
    for path in web_files:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert alias.name != "logging" and not alias.name.startswith("logging."), f"{path} 导入了 logging"
            elif isinstance(node, ast.ImportFrom):
                mod = node.module or ""
                assert mod != "logging" and not mod.startswith("logging."), f"{path} 从 logging 导入"
    print("  -> core/web/* 零 logging 导入检查通过")


def run_all_tests():
    print("=" * 52)
    print("开始执行可视化设置页后端离线验证...")
    print("=" * 52)
    test_spec_matches_schema()
    test_validation()
    test_public_values_and_defaults()
    test_cache_summary_and_cleanup()
    test_spec_payload_shape()
    test_app_config_load_and_respect_empty()
    test_web_no_builtin_logging()
    print("=" * 52)
    print("[PASS] Web settings tests passed successfully!")
    print("=" * 52)


if __name__ == "__main__":
    run_all_tests()
