"""设置页 Web API 的离线单测：保存配置、扫码登录、缓存清理、最近观看。

用假插件对象替代 AstrBot 运行时；不访问网络。
"""

import ast
import asyncio
import json
import os
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

STUB_ROOT = PROJECT_ROOT / "tests" / "stub"
if str(STUB_ROOT) not in sys.path:
    sys.path.insert(0, str(STUB_ROOT))

from core.bili.auth import PollResult, QrCodeSession
from core.config import AppConfig
from core.engine.session import SessionStore
from core.models import CleanedVideoBundle, RawVideoMeta
from core.vision.ffmpeg import MediaExtractor
from core.web import api as web_api
from core.web.api import PluginWebAPI


class FakeCredentialManager:
    def __init__(self):
        self.sessdata = ""
        self.cleared = False

    def get_sessdata(self):
        return self.sessdata

    def save(self, credentials):
        self.sessdata = str(credentials.get("sessdata") or "")

    def clear(self):
        self.sessdata = ""
        self.cleared = True


class FakeQrService:
    def __init__(self):
        self.qr_path = None

    def request_qrcode(self, qr_dir):
        path = Path(qr_dir) / "qr.png"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"\x89PNG\r\n\x1a\nfake")
        self.qr_path = path
        return QrCodeSession(url="https://passport.example/qr", qrcode_key="key-1", qr_image_path=path)

    def poll_status(self, key):
        return PollResult(code=0, message="ok", credentials={"sessdata": "sess-1"})


class FakePlugin:
    def __init__(self, root: Path, data: Path):
        self.cfg = AppConfig()
        self._plugin_config = None
        self._media_extractor = MediaExtractor("ffmpeg")
        self._transcripts = SimpleNamespace(ttl_seconds=0)
        self._session_store = SessionStore()
        self._cred_manager = FakeCredentialManager()
        self._qr_service = FakeQrService()
        self._active_jobs = {}

    async def _run_in_pool(self, func, *args):
        return func(*args)

    def _get_bili_client(self):
        raise RuntimeError("offline test: no bili client")


def bundle() -> CleanedVideoBundle:
    meta = RawVideoMeta(
        bvid="BV1MwxY63Eu9",
        aid=1,
        cid=2,
        title="蓝甲赛特塔124层",
        desc="",
        up_name="up",
        up_uid=3,
        duration=374,
        pubdate=0,
    )
    return CleanedVideoBundle(
        meta=meta,
        clean_desc="",
        timestamps_outline=[],
        subtitles=[],
        pinned_comment=None,
        curated_comments=[],
        high_energy_points=[],
        gameplay=True,
    )


async def run_async() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp) / "plugin"
        data = Path(tmp) / "data"
        root.mkdir()
        data.mkdir()
        (data / "frames" / "BV1").mkdir(parents=True)
        (data / "frames" / "BV1" / "a.jpg").write_bytes(b"x" * 128)
        (data / "transcripts").mkdir()
        (data / "transcripts" / "BV1.json").write_text("{}", encoding="utf-8")
        (data / "credentials.json").write_text("{}", encoding="utf-8")

        plugin = FakePlugin(root, data)
        plugin._session_store.put(
            "aiocqhttp:GroupMessage:1", bundle(), "digest", frame_paths=["/tmp/a.jpg"]
        )
        api = PluginWebAPI(plugin, root, data, "astrbot_plugin_bilibili_watch", "2.0.0")

        print(">>> [测试 1] 状态 / 设置 / 最近观看 / 诊断...")
        status = await api.get_status()
        assert status["version"] == "2.0.0"
        assert status["cache"]["total_bytes"] >= 130
        assert status["login"]["logged_in"] is False
        assert status["delivery_style"] == "tool"
        assert status["hybrid_visual_enabled"] is True
        assert status["video_cache_ttl_minutes"] == 30

        settings = await api.get_settings()
        assert len(settings["groups"]) == 6
        assert len(settings["values"]) >= 20
        assert settings["values"]["delivery_style"] == "tool"
        assert settings["values"]["hybrid_visual_enabled"] is True
        assert settings["values"]["video_cache_ttl_minutes"] == 30
        assert settings["values"]["send_keyframe_image"] is False
        assert "mimo_api_key" not in settings["values"]

        videos = await api.get_videos()
        assert videos["items"][0]["bvid"] == "BV1MwxY63Eu9"
        assert videos["items"][0]["gameplay"] is True

        diagnostics = await api.get_diagnostics()
        assert diagnostics["python"] and "registered_apis" in diagnostics
        print("  -> 状态/分组/最近观看/诊断正常")

        print(">>> [测试 2] 保存设置并热重载...")
        payload = {
            "values": {
                "user_daily_quota": 33,
                "mimo_api_key": "sk-test",
                "transcript_ttl_hours": 12,
                "delivery_style": "persona",
                "hybrid_visual_enabled": False,
                "video_cache_ttl_minutes": 60,
                "send_keyframe_image": True,
            }
        }
        original_json = web_api.json_body

        async def fake_json(default=None):
            return payload

        web_api.json_body = fake_json
        try:
            result = await api.save_settings()
            assert result.get("saved") is True, result
            assert plugin.cfg.user_daily_quota == 33
            assert plugin.cfg.mimo_api_key == "sk-test"
            assert plugin._transcripts.ttl_seconds == 12 * 3600
            assert plugin.cfg.delivery_style == "persona"
            assert plugin.cfg.hybrid_visual_enabled is False
            assert plugin.cfg.video_cache_ttl_minutes == 60
            assert plugin.cfg.send_keyframe_image is True
            saved = json.loads((root / "config.json").read_text(encoding="utf-8"))
            assert saved["user_daily_quota"] == 33
            assert saved["delivery_style"] == "persona"
            assert saved["video_cache_ttl_minutes"] == 60

            status = await api.get_status()
            assert status["delivery_style"] == "persona"
            assert status["hybrid_visual_enabled"] is False
            assert status["video_cache_ttl_minutes"] == 60

            settings = await api.get_settings()
            assert settings["values"]["user_daily_quota"] == 33
            assert settings["values"]["delivery_style"] == "persona"
            assert settings["values"]["hybrid_visual_enabled"] is False
            assert settings["values"]["video_cache_ttl_minutes"] == 60
            assert settings["values"]["send_keyframe_image"] is True
            assert settings["secrets_present"]["mimo_api_key"] is True

            payload = {"keys": ["user_daily_quota", "delivery_style", "video_cache_ttl_minutes"]}
            reset = await api.reset_settings()
            assert reset.get("saved") is True
            assert plugin.cfg.user_daily_quota == 20
            assert plugin.cfg.delivery_style == "tool"
            assert plugin.cfg.video_cache_ttl_minutes == 30
            assert plugin.cfg.mimo_api_key == "sk-test", "恢复默认不应清空密钥"
        finally:
            web_api.json_body = original_json
        print("  -> 保存/热重载/恢复默认均正确")

        print(">>> [测试 3] 扫码登录流程...")
        qr = await api.login_qr()
        assert qr["key"] == "key-1"
        assert qr["image"].startswith("data:image/png;base64,")
        assert not plugin._qr_service.qr_path.exists(), "二维码 PNG 读取后应删除"

        original_query = web_api.query_get
        web_api.query_get = lambda name, default=None: "key-1"
        try:
            poll = await api.login_status()
            assert poll["state"] == "confirmed"
            assert plugin._cred_manager.get_sessdata() == "sess-1"
            assert poll["login"]["logged_in"] is True

            account = await api.login_account()
            assert account["logged_in"] is True
        finally:
            web_api.query_get = original_query

        out = await api.login_logout()
        assert out["cleared"] is True
        assert plugin._cred_manager.cleared is True
        print("  -> 生成二维码/确认登录/账号/退出均正确")

        print(">>> [测试 4] 缓存清理与任务保护...")
        original_json = web_api.json_body

        async def cleanup_json(default=None):
            return {"target": "transcripts"}

        web_api.json_body = cleanup_json
        try:
            result = await api.cleanup_cache()
            assert result["ok"] is True
            assert not (data / "transcripts").exists()
            assert (data / "credentials.json").exists()

            async def frames_json(default=None):
                return {"target": "frames"}

            web_api.json_body = frames_json
            plugin._active_jobs["x"] = object()
            result = await api.cleanup_cache()
            assert result.get("status") == "error", "有任务时应拒绝清理截图"
        finally:
            web_api.json_body = original_json
        print("  -> 分类清理/凭据保护/任务保护均正确")


class FakeAstrBotConfig(dict):
    """模拟 AstrBot 的 AstrBotConfig：dict 子类 + save_config_async。"""

    def __init__(self, data: dict):
        super().__init__(data)
        self.config_path = "C:/AstrBot/data/config/fake_config.json"
        self.saved = []

    async def save_config_async(self, values, indent=2):
        self.update(values)
        self.saved.append(dict(values))
        return True


async def run_astrbot_config_case() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp) / "plugin"
        data = Path(tmp) / "data"
        root.mkdir()
        data.mkdir()
        plugin = FakePlugin(root, data)
        plugin._plugin_config = FakeAstrBotConfig(
            {
                "user_daily_quota": 20,
                "cooldown_seconds": 15,
                "ack_template": "hi",
                "mimo_api_key": "sk-old",
            }
        )
        api = PluginWebAPI(plugin, root, data, "astrbot_plugin_bilibili_watch", "2.0.0")
        original_json = web_api.json_body

        async def fake_json(default=None):
            return {"values": {"cooldown_seconds": 7, "mimo_api_key": "sk-new"}}

        web_api.json_body = fake_json
        try:
            result = await api.save_settings()
            assert result.get("saved") is True, result
            assert plugin._plugin_config.saved, "未走 AstrBotConfig.save_config_async"
            assert plugin.cfg.cooldown_seconds == 7
            assert plugin.cfg.mimo_api_key == "sk-new"
            assert not (root / "config.json").exists(), "AstrBot 环境下不应回退写 config.json"
            settings = await api.get_settings()
            assert settings["config_path"].endswith("fake_config.json")
        finally:
            web_api.json_body = original_json
    print("  -> AstrBotConfig 保存分支正常")


async def run_empty_clear_cases() -> None:
    print(">>> [测试 5] WebUI 显式清空覆盖 env/config.json 且不破坏初始空默认回退...")
    saved_env = {k: os.environ.get(k) for k in ("VISION_PROVIDER_ID", "MIMO_API_KEY")}
    original_json = web_api.json_body
    try:
        os.environ["VISION_PROVIDER_ID"] = "env/vision"
        os.environ["MIMO_API_KEY"] = "sk-env"

        # Case A: AstrBotConfig 初始 "" 回退 env/config.json；显式清空后置空且后续保存其他项不复活
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "plugin"
            data = Path(tmp) / "data"
            root.mkdir()
            data.mkdir()
            (root / "config.json").write_text(
                json.dumps({"vision_provider_id": "file/vision", "mimo_api_key": "sk-file"}),
                encoding="utf-8",
            )
            plugin = FakePlugin(root, data)
            plugin._plugin_config = FakeAstrBotConfig(
                {
                    "vision_provider_id": "",
                    "mimo_api_key": "",
                    "user_daily_quota": 20,
                    "cooldown_seconds": 15,
                }
            )
            plugin.cfg = AppConfig.load(root, plugin._plugin_config)
            assert plugin.cfg.vision_provider_id == "env/vision"
            assert plugin.cfg.mimo_api_key == "sk-env"

            api = PluginWebAPI(plugin, root, data, "astrbot_plugin_bilibili_watch", "2.0.0")
            settings = await api.get_settings()
            assert settings["values"]["vision_provider_id"] == "env/vision"
            assert settings["secrets_present"]["mimo_api_key"] is True

            payload: dict = {}

            async def fake_json(default=None):
                return payload

            web_api.json_body = fake_json

            # 保存无关项：未触碰的 "" 仍回退 env
            payload = {"values": {"user_daily_quota": 15}}
            res = await api.save_settings()
            assert res.get("saved") is True
            assert plugin.cfg.vision_provider_id == "env/vision"
            assert plugin.cfg.mimo_api_key == "sk-env"

            # 显式清空 vision_provider_id 与 mimo_api_key
            payload = {"values": {"vision_provider_id": "", "mimo_api_key": "__clear__"}}
            res = await api.save_settings()
            assert res.get("saved") is True, res
            assert plugin.cfg.vision_provider_id == "", f"未清空 vision_provider_id: {plugin.cfg.vision_provider_id!r}"
            assert plugin.cfg.mimo_api_key == "", f"未清空 mimo_api_key: {plugin.cfg.mimo_api_key!r}"
            assert res["values"]["vision_provider_id"] == ""
            assert res["secrets_present"]["mimo_api_key"] is False

            # 后续再保存其它项，已清空的键保持清空，不从 env/config.json 复活
            payload = {"values": {"cooldown_seconds": 9}}
            res = await api.save_settings()
            assert res.get("saved") is True
            assert plugin.cfg.cooldown_seconds == 9
            assert plugin.cfg.vision_provider_id == ""
            assert plugin.cfg.mimo_api_key == ""

            # 后续重新设为非空，从 _cleared_keys 移除并生效
            payload = {"values": {"vision_provider_id": "custom/v2", "mimo_api_key": "sk-custom"}}
            res = await api.save_settings()
            assert res.get("saved") is True
            assert plugin.cfg.vision_provider_id == "custom/v2"
            assert plugin.cfg.mimo_api_key == "sk-custom"
            assert "vision_provider_id" not in api._cleared_keys
            assert "mimo_api_key" not in api._cleared_keys

        # Case B: 独立 config.json 模式（无 _plugin_config）同样可显式清空 env 变量
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "plugin"
            data = Path(tmp) / "data"
            root.mkdir()
            data.mkdir()
            plugin = FakePlugin(root, data)
            plugin.cfg = AppConfig.load(root)
            assert plugin.cfg.vision_provider_id == "env/vision"
            assert plugin.cfg.mimo_api_key == "sk-env"

            api = PluginWebAPI(plugin, root, data, "astrbot_plugin_bilibili_watch", "2.0.0")
            payload = {"values": {"vision_provider_id": "", "mimo_api_key": "__clear__"}}

            async def fake_json_b(default=None):
                return payload

            web_api.json_body = fake_json_b
            res = await api.save_settings()
            assert res.get("saved") is True, res
            assert plugin.cfg.vision_provider_id == ""
            assert plugin.cfg.mimo_api_key == ""
    finally:
        web_api.json_body = original_json
        for k, v in saved_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
    print("  -> 初始空默认回退 / 显式清空覆盖 env 与 config.json / 重设恢复均正确")


async def run_v2_orchestrator_hot_reload_case() -> None:
    print(">>> [测试 6] v2.0 _orchestrator / _guard 热重载与任务保护...")
    original_json = web_api.json_body
    try:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "plugin"
            data = Path(tmp) / "data"
            root.mkdir()
            data.mkdir()
            (data / "frames" / "BV2").mkdir(parents=True)
            (data / "frames" / "BV2" / "a.jpg").write_bytes(b"y" * 64)

            plugin = FakePlugin(root, data)
            fake_subagent = SimpleNamespace(cfg=plugin.cfg)
            fake_orchestrator = SimpleNamespace(
                cfg=plugin.cfg,
                media_extractor=plugin._media_extractor,
                subagent=fake_subagent,
                transcripts=plugin._transcripts,
                _bili_client=object(),
                _bili_client_sig=("old",),
            )
            fake_guard = SimpleNamespace(cfg=plugin.cfg, active_jobs={})
            plugin._orchestrator = fake_orchestrator
            plugin._guard = fake_guard
            plugin._subagent = fake_subagent

            api = PluginWebAPI(plugin, root, data, "astrbot_plugin_bilibili_watch", "2.0.0")
            status = await api.get_status()
            assert status["version"] == "2.0.0"

            payload = {
                "values": {
                    "cooldown_seconds": 42,
                    "transcript_ttl_hours": 24,
                    "ffmpeg_path": "/custom/ffmpeg",
                }
            }

            async def fake_json(default=None):
                return payload

            web_api.json_body = fake_json
            res = await api.save_settings()
            assert res.get("saved") is True, res
            assert fake_orchestrator.cfg is plugin.cfg
            assert fake_orchestrator.cfg.cooldown_seconds == 42
            assert isinstance(fake_orchestrator.media_extractor, MediaExtractor)
            assert fake_orchestrator.media_extractor is plugin._media_extractor
            assert fake_orchestrator._bili_client is None
            assert fake_orchestrator._bili_client_sig is None
            assert fake_subagent.cfg is plugin.cfg
            assert fake_guard.cfg is plugin.cfg
            assert plugin._transcripts.ttl_seconds == 24 * 3600

            # _active_jobs 为空时，通过 _guard.active_jobs 仍可拒绝清理 frames
            fake_guard.active_jobs["job-1"] = object()

            async def frames_json(default=None):
                return {"target": "frames"}

            web_api.json_body = frames_json
            blocked = await api.cleanup_cache()
            assert blocked.get("status") == "error", f"应通过 _guard.active_jobs 保护正在进行的任务: {blocked}"
    finally:
        web_api.json_body = original_json

    # 校验测试文件本身及 core/web/api.py 零内置 logging 导入
    for path in (PROJECT_ROOT / "core/web/api.py", Path(__file__).resolve()):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert alias.name != "logging" and not alias.name.startswith("logging.")
            elif isinstance(node, ast.ImportFrom):
                mod = node.module or ""
                assert mod != "logging" and not mod.startswith("logging.")
    print("  -> v2.0 _orchestrator/_guard 热重载、任务保护与零 logging 检查均通过")


def main() -> None:
    print("=" * 52)
    print("开始执行设置页 Web API 离线验证...")
    print("=" * 52)
    asyncio.run(run_async())
    asyncio.run(run_astrbot_config_case())
    asyncio.run(run_empty_clear_cases())
    asyncio.run(run_v2_orchestrator_hot_reload_case())
    print("=" * 52)
    print("[PASS] Web API tests passed successfully!")
    print("=" * 52)


if __name__ == "__main__":
    main()
