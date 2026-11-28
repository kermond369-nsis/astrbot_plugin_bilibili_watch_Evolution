"""运行期流控、权限判定与活跃任务状态管理（GuardManager）。"""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any

from core.config import AppConfig

PLUGIN_COMMAND_NAMES: frozenset[str] = frozenset(
    {
        "看视频",
        "bwatch",
        "看主页",
        "bup",
        "看帧",
        "bframe",
        "bili登录",
        "bili_login",
        "bili注销",
        "bili_logout",
        "bili状态",
        "bili_status",
    }
)

SLASH_COMMAND_PREFIXES: tuple[str, ...] = (
    "/看视频",
    "/bwatch",
    "/看主页",
    "/bup",
    "/看帧",
    "/bframe",
    "/bili",
)


@dataclass
class ActiveJob:
    """单个会话正在执行中的视频感知任务快照。"""

    started: float
    stage: str
    bvid: str = ""
    title: str = ""


class GuardManager:
    """集中管理活跃任务、待触发队列、冷却时间与用户日配额。"""

    def __init__(self, cfg: AppConfig):
        self.cfg = cfg
        self.active_jobs: dict[str, ActiveJob] = {}
        self.pending_triggers: dict[str, dict[str, Any]] = {}
        self.cooldown: dict[str, float] = {}
        self.user_quota: dict[str, tuple[str, int]] = {}

    def update_config(self, cfg: AppConfig) -> None:
        self.cfg = cfg

    def clear(self) -> None:
        self.active_jobs.clear()
        self.pending_triggers.clear()

    @staticmethod
    def is_plugin_command(text: str) -> bool:
        """判断文本是否为本插件的显式指令（含带斜杠或不带斜杠前缀）。"""
        stripped_lower = (text or "").strip().lower()
        if not stripped_lower:
            return False
        if any(stripped_lower.startswith(prefix) for prefix in SLASH_COMMAND_PREFIXES):
            return True
        first_token = stripped_lower.split()[0].lstrip("/")
        return first_token in PLUGIN_COMMAND_NAMES

    @staticmethod
    def is_admin(event: Any) -> bool:
        """兼容方法或布尔属性形式的管理员判定。"""
        if event is None:
            return False
        flag = getattr(event, "is_admin", False)
        try:
            return bool(flag() if callable(flag) else flag)
        except Exception:
            return False

    def quota_ok(self, event: Any) -> bool:
        """校验并扣减单用户每日看片配额（<=0 不限，管理员可按配置豁免）。"""
        quota = int(getattr(self.cfg, "user_daily_quota", 0) or 0)
        if quota <= 0:
            return True

        getter = getattr(event, "get_sender_id", None)
        sender = str(getter() if callable(getter) else (getattr(event, "sender_id", "") or "")).strip()
        if not sender:
            return True

        if getattr(self.cfg, "quota_exempt_admins", True) and self.is_admin(event):
            return True

        today = time.strftime("%Y-%m-%d")
        if len(self.user_quota) > 512:
            self.user_quota = {k: v for k, v in self.user_quota.items() if v[0] == today}

        key = f"{today}|{sender}"
        used = self.user_quota.get(key, (today, 0))[1]
        if used >= quota:
            return False
        self.user_quota[key] = (today, used + 1)
        return True

    def cooldown_ok(self, umo: str) -> bool:
        """校验并刷新指定会话的触发冷却窗口。"""
        cd = max(0, int(getattr(self.cfg, "cooldown_seconds", 0) or 0))
        if cd <= 0:
            return True
        now = time.monotonic()
        last = self.cooldown.get(umo)
        if last is not None and (now - last) < cd:
            return False
        self.cooldown[umo] = now
        return True


__all__ = [
    "PLUGIN_COMMAND_NAMES",
    "SLASH_COMMAND_PREFIXES",
    "ActiveJob",
    "GuardManager",
]
