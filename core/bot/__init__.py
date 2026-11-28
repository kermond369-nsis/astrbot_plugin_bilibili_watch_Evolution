"""AstrBot 交互适配子系统（core.bot）：触发钩子、显式指令与 LLM 工具。"""

from core.bot.commands import (
    handle_cmd_frame,
    handle_cmd_login,
    handle_cmd_logout,
    handle_cmd_status,
    handle_cmd_up,
    handle_cmd_watch,
)
from core.bot.tools import (
    VALID_FRAME_REGIONS,
    format_up_candidates,
    format_up_profile,
    tool_frame,
    tool_transcript,
    tool_up,
    tool_watch,
)
from core.bot.triggers import (
    extract_user_question,
    handle_llm_request,
    handle_message_detect,
    handle_waiting_notice,
    inject_temp_context,
    suppress_watch_tool,
)

__all__ = [
    # triggers
    "extract_user_question",
    "inject_temp_context",
    "suppress_watch_tool",
    "handle_waiting_notice",
    "handle_message_detect",
    "handle_llm_request",
    # commands
    "handle_cmd_watch",
    "handle_cmd_frame",
    "handle_cmd_up",
    "handle_cmd_login",
    "handle_cmd_logout",
    "handle_cmd_status",
    # tools
    "VALID_FRAME_REGIONS",
    "format_up_profile",
    "format_up_candidates",
    "tool_watch",
    "tool_transcript",
    "tool_frame",
    "tool_up",
]
