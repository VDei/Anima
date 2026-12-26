"""Core autonomous being engine."""

_HOME_OF = {
    "BeingRoom": "being",
    "CHARTER": "charter",
    "DEFAULT_VOICE_SEED": "charter",
    "World": "world",
    "build_system_prompt": "charter",
    "build_wake_message": "charter",
    "create_being_record": "being",
    "run_episode": "episode",
    "update_being_identity": "being",
}
__all__ = list(_HOME_OF)


def __getattr__(name: str):
    # The tools need `core.being`, and `core.world` needs the tools: loading everything here would make a circle.
    if name in _HOME_OF:
        from importlib import import_module
        return getattr(import_module(f".{_HOME_OF[name]}", __name__), name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
