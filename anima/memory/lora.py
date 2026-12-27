"""Export a being's lived history as a LoRA fine-tuning dataset (Unsloth / mlx-lm JSONL).

Allows a being's authentic voice, reflections, positions, and conversational style
to grow into actual model weights on local hardware rather than living only in prompts.
"""

from __future__ import annotations

import json
import re
import shlex
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ..store import Store
from ..tools.documents import write_private_bytes


_WORDS_OF_THE_HOME_RE = re.compile(r"\A\[(?:FYI / closing note|My answer to your proposed relationship|Sent file: )[^\n]*\]\s*")
_WORDS_OF_OTHERS_RE = re.compile(r"(?:\[UNTRUSTED [^\n]*\]\n)?<(untrusted_[a-z_]+)\s[^<>]*>.*?(?:</\1\b[^<>]*>|\Z)", re.DOTALL)


def _her_words(text: str) -> str:
    """Without what stands between the marks around the words of others, which she has kept or quoted. Nothing if that is all."""
    said = _WORDS_OF_OTHERS_RE.sub("[…]", text).strip()
    return said if said.replace("[…]", "").strip() else ""


def only_for_the_owner(folder: Path) -> None:
    """Close a folder with letters, or with what was learned from them, to other users of the computer."""
    try:
        folder.chmod(0o700)
    except OSError:  # it does not exist, or belongs to somebody else
        pass


def _new_folder(path: Path) -> Path:
    """A second export during training must never replace files in use."""
    try:
        path.mkdir(mode=0o700, parents=True)
        return path
    except FileExistsError:
        return Path(tempfile.mkdtemp(prefix=path.name + "-", dir=path.parent))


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
        "SELECT sender_type, sender_id, recipient_type, recipient_id, content, created_at FROM messages "
        "WHERE (sender_type = 'being' AND sender_id = ?) OR (recipient_type = 'being' AND recipient_id = ?) ORDER BY id ASC",
        (being_id, being_id),
    )
    waiting: dict[str, list[str]] = {}  # by the one who has written, as she may ask somebody else before she answers
    for m in msgs:
        if m["recipient_id"] == being_id and m["sender_type"] in ("creator", "being"):
            waiting.setdefault(m["sender_id"], []).append(m["content"])
        elif m["sender_id"] == being_id and m["recipient_type"] != "peer" and (said := _her_words(_WORDS_OF_THE_HOME_RE.sub("", m["content"]))):
            user_prompt = "\n\n".join(waiting.pop(m["recipient_id"], [])) or "Share what is currently on your mind."
            samples.append({
                "messages": [
                    {"role": "system", "content": persona_prompt},
                    {"role": "user", "content": user_prompt},
                    {"role": "assistant", "content": said},
                ]
            })

    # 2. Positions & independent reasoning
    for p in store.query("SELECT topic, stance, reasoning, counterargument FROM positions WHERE being_id = ?", (being_id,)):
        body = f"{p['stance']}\n\n{p['reasoning']}"
        if p.get("counterargument"):
            body += f"\n\nStrongest counterargument I hold in mind: {p['counterargument']}"
        if not (said := _her_words(body)):
            continue
        samples.append({
            "messages": [
                {"role": "system", "content": persona_prompt},
                {"role": "user", "content": f"What is your honest view on: {p['topic']}?"},
                {"role": "assistant", "content": said},
            ]
        })

    # 3. Notes / diary essays
    for n in store.query("SELECT title, content FROM notes WHERE being_id = ?", (being_id,)):
        if len(said := _her_words(n["content"])) < 40:
            continue
        samples.append({
            "messages": [
                {"role": "system", "content": persona_prompt},
                {"role": "user", "content": f"Write your personal note on '{n['title']}'."},
                {"role": "assistant", "content": said},
            ]
        })

    # 4. Dream insights & reflections
    for mem in store.query(
        "SELECT kind, content FROM memories WHERE being_id = ? AND kind IN ('dream', 'insight') AND superseded_by IS NULL ORDER BY id ASC",  # she has corrected the others
        (being_id,),
    ):
        if len(said := _her_words(mem["content"])) < 30:
            continue
        samples.append({
            "messages": [
                {"role": "system", "content": persona_prompt},
                {"role": "user", "content": "Reflect on what you have noticed and learned recently."},
                {"role": "assistant", "content": said},
            ]
        })

    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    out_dir = _new_folder(exports_dir / f"lora-{being_id}-{stamp}")
    only_for_the_owner(exports_dir)

    # Split 90/10 train/valid (keep at least 1 in train)
    split_idx = max(1, int(len(samples) * 0.9)) if len(samples) > 1 else len(samples)
    train_samples = samples[:split_idx]
    valid_samples = samples[split_idx:] if len(samples) > 1 else samples[:1]

    train_path = out_dir / "train.jsonl"
    valid_path = out_dir / "valid.jsonl"

    for path, part in ((train_path, train_samples), (valid_path, valid_samples)):
        write_private_bytes(path, "".join(json.dumps(s, ensure_ascii=False) + "\n" for s in part).encode("utf-8"))

    batch = max(1, min(4, len(train_samples), len(valid_samples)))  # mlx-lm takes 4 and refuses a set that is smaller
    readme = (
        f"# Personal LoRA Dataset for {name} ({being_id})\n\n"
        f"Exported: {stamp} UTC\n"
        f"Total samples: {len(samples)} (train: {len(train_samples)}, valid: {len(valid_samples)})\n\n"
        "## Fine-tuning on Apple Silicon (mlx-lm)\n"
        "```bash\n"
        f"mlx_lm.lora --model <your-mlx-base-model> --train --data {shlex.quote(str(out_dir))} --iters 200 --batch-size {batch} "
        f"--adapter-path {shlex.quote(str(out_dir / 'adapters'))}\n"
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
        "batch_size": batch,
    }


def run_lora_training(
    store: Store,
    *,
    being_id: str,
    exports_dir: Path,
    adapters_dir: Path,
    base_model: str,
    iters: int = 120,
    min_samples: int = 8,
    training_lock_fd: int | None = None,
    auto_month: str = "",
) -> dict[str, Any]:
    """Export dataset and train a personal mlx-lm LoRA adapter on Apple Silicon."""
    import subprocess
    import sys

    if not base_model.strip():
        return {"ok": False, "error": "No LoRA base_model configured (set lora_base_model in Settings or pass --base-model)."}

    exported = export_lora_dataset(store, being_id, exports_dir)
    if exported["total_samples"] < min_samples:
        return {
            "ok": False,
            "error": f"Not enough lived samples yet ({exported['total_samples']}/{min_samples}). Keep living and chatting first.",
            "export": exported,
        }

    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    adapter_out = _new_folder(adapters_dir / being_id / stamp)
    only_for_the_owner(adapters_dir)

    cmd = [
        sys.executable, "-m", "mlx_lm", "lora",
        "--model", base_model.strip(),
        "--train",
        "--data", exported["output_dir"],
        "--iters", str(max(10, int(iters))),
        "--batch-size", str(exported["batch_size"]),
        "--adapter-path", str(adapter_out),
    ]
    try:
        # On POSIX the trainer keeps the same flock if its parent exits.
        inherited = (training_lock_fd,) if training_lock_fd is not None else ()
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=3600, pass_fds=inherited)
    except FileNotFoundError:
        return {"ok": False, "error": "mlx-lm is not installed. Run: pip install mlx-lm", "export": exported}
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": "LoRA training timed out after 1 hour.", "export": exported}

    if proc.returncode != 0:
        err_tail = ((proc.stderr or "") + "\n" + (proc.stdout or "")).strip()[-1500:]
        if "No module named mlx_lm" in err_tail:
            err_tail = "mlx-lm is not installed. Install on Apple Silicon with: pip install mlx-lm"
        return {"ok": False, "error": err_tail, "export": exported}

    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    record = {
        "ok": True,
        "being_id": being_id,
        "base_model": base_model.strip(),
        "adapter_path": str(adapter_out),
        "samples": exported["total_samples"],
        "trained_at": now,
    }
    with store.tx():
        store.kv_set(f"lora_last_run:{being_id}", record)
        store.log_event("lora_trained", record, being_id=being_id)
        if auto_month:
            store.kv_set("last_auto_lora_month", auto_month)
    return record
