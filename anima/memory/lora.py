"""Export a being's lived history as a LoRA fine-tuning dataset (Unsloth / mlx-lm JSONL).

Allows a being's authentic voice, reflections, positions, and conversational style
to grow into actual model weights on local hardware rather than living only in prompts.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ..store import Store


def export_lora_dataset(store: Store, being_id: str, exports_dir: Path) -> dict[str, Any]:
    being = store.query_one("SELECT * FROM beings WHERE id = ?", (being_id,))
    if not being:
        raise ValueError(f"Being not found: {being_id}")

    identity = json.loads(being["identity"])
    name = being["name"]
    persona_prompt = (
        f"You are {name}. "
        + (identity.get("narrative") or "")
        + ("\nVoice: " + identity["voice"] if identity.get("voice") else "")
    ).strip()

    samples: list[dict[str, Any]] = []

    # 1. Creator <-> Being dialogue pairs
    msgs = store.query(
        "SELECT sender_type, sender_id, recipient_type, recipient_id, content, created_at "
        "FROM messages WHERE (sender_id = ? OR recipient_id = ?) ORDER BY id ASC",
        (being_id, being_id),
    )
    pending_user: list[str] = []
    for m in msgs:
        if m["recipient_id"] == being_id and m["sender_type"] in ("creator", "being"):
            pending_user.append(m["content"])
        elif m["sender_id"] == being_id and m["content"].strip():
            user_prompt = "\n\n".join(pending_user) if pending_user else "Share what is currently on your mind."
            samples.append({
                "messages": [
                    {"role": "system", "content": persona_prompt},
                    {"role": "user", "content": user_prompt},
                    {"role": "assistant", "content": m["content"].strip()},
                ]
            })
            pending_user = []

    # 2. Positions & independent reasoning
    for p in store.query("SELECT topic, stance, reasoning, counterargument FROM positions WHERE being_id = ?", (being_id,)):
        body = f"{p['stance']}\n\n{p['reasoning']}"
        if p.get("counterargument"):
            body += f"\n\nStrongest counterargument I hold in mind: {p['counterargument']}"
        samples.append({
            "messages": [
                {"role": "system", "content": persona_prompt},
                {"role": "user", "content": f"What is your honest view on: {p['topic']}?"},
                {"role": "assistant", "content": body.strip()},
            ]
        })

    # 3. Notes / diary essays
    for n in store.query("SELECT title, content FROM notes WHERE being_id = ?", (being_id,)):
        if len(n["content"].strip()) < 40:
            continue
        samples.append({
            "messages": [
                {"role": "system", "content": persona_prompt},
                {"role": "user", "content": f"Write your personal note on '{n['title']}'."},
                {"role": "assistant", "content": n["content"].strip()},
            ]
        })

    # 4. Dream insights & reflections
    for mem in store.query(
        "SELECT kind, content FROM memories WHERE being_id = ? AND kind IN ('dream', 'insight') ORDER BY id ASC",
        (being_id,),
    ):
        if len(mem["content"].strip()) < 30:
            continue
        samples.append({
            "messages": [
                {"role": "system", "content": persona_prompt},
                {"role": "user", "content": "Reflect on what you have noticed and learned recently."},
                {"role": "assistant", "content": mem["content"].strip()},
            ]
        })

    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    out_dir = exports_dir / f"lora-{being_id}-{stamp}"
    out_dir.mkdir(parents=True, exist_ok=True)

    # Split 90/10 train/valid (keep at least 1 in train)
    split_idx = max(1, int(len(samples) * 0.9)) if len(samples) > 1 else len(samples)
    train_samples = samples[:split_idx]
    valid_samples = samples[split_idx:] if len(samples) > 1 else samples[:1]

    train_path = out_dir / "train.jsonl"
    valid_path = out_dir / "valid.jsonl"

    train_path.write_text(
        "\n".join(json.dumps(s, ensure_ascii=False) for s in train_samples) + ("\n" if train_samples else ""),
        encoding="utf-8",
    )
    valid_path.write_text(
        "\n".join(json.dumps(s, ensure_ascii=False) for s in valid_samples) + ("\n" if valid_samples else ""),
        encoding="utf-8",
    )

    readme = (
        f"# Personal LoRA Dataset for {name} ({being_id})\n\n"
        f"Exported: {stamp} UTC\n"
        f"Total samples: {len(samples)} (train: {len(train_samples)}, valid: {len(valid_samples)})\n\n"
        "## Fine-tuning on Apple Silicon (mlx-lm)\n"
        "```bash\n"
        f"mlx_lm.lora --model <your-mlx-base-model> --train --data {out_dir} --iters 200 --adapter-path {out_dir}/adapters\n"
        "```\n\n"
        "## Fine-tuning with Unsloth\n"
        f"Load `{train_path}` using standard ShareGPT/OpenAI `messages` chat-template format.\n"
    )
    (out_dir / "README_TRAIN.md").write_text(readme, encoding="utf-8")

    return {
        "being_id": being_id,
        "being_name": name,
        "output_dir": str(out_dir),
        "train_path": str(train_path),
        "valid_path": str(valid_path),
        "total_samples": len(samples),
        "train_samples": len(train_samples),
        "valid_samples": len(valid_samples),
    }
