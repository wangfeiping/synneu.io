"""本机工具。只加载配置里 tools 列出的模块（macos、linux），没列出的工具对模型不存在。"""
from importlib import import_module

from core.settings import TOOLS
from tools.common import (  # noqa: F401
    REGISTRY, ToolResult, denied_reason, describe_action, execute, needs_confirmation, openai_tools, scope, stop_running,
    text_only,
)

for _name in TOOLS:
    import_module(f"tools.{_name}")
