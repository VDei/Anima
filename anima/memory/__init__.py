"""Memory subsystem: hybrid associative recall, sleep dreaming/consolidation, and LoRA export."""

from .dreaming import consolidate_sleep, should_dream
from .lora import export_lora_dataset
from .recall import MemoryEngine

__all__ = ["MemoryEngine", "consolidate_sleep", "should_dream", "export_lora_dataset"]
