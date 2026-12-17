"""Tool definitions and execution for Anima beings."""

__all__ = ["TOOL_SCHEMAS", "ToolContext", "available_tools", "execute_tool"]


def __getattr__(name: str):
    if name in __all__:
        from . import registry
        return getattr(registry, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
