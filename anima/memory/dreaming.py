"""Sleep consolidation ('Dreaming'): distills older episodes into autobiographical memory."""

from __future__ import annotations

import json
import re
from typing import Any

from ..providers.router import ModelRouter
from ..store import Store, utc_now
from .recall import MemoryEngine


def should_dream(store: Store, being_id: str, *, threshold: int = 5) -> bool:
    row = store.query_one(
        "SELECT COUNT(*) AS n FROM episodes WHERE being_id = ? AND status = 'done' "
        "AND consolidated = 0 AND trigger != 'dream'",
        (being_id,),
    )
    return bool(row and int(row["n"]) >= max(1, threshold))


def _extract_json_block(text: str) -> dict[str, Any] | None:
    if not text:
        return None
    fenced = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.DOTALL)
    candidate = fenced.group(1) if fenced else text
    start = candidate.find("{")
    end = candidate.rfind("}")
    if start == -1 or end <= start:
        return None
    try:
        obj = json.loads(candidate[start:end + 1])
        return obj if isinstance(obj, dict) else None
    except json.JSONDecodeError:
        return None


def consolidate_sleep(
    store: Store,
    memory: MemoryEngine,
    router: ModelRouter,
    being_row: dict[str, Any],
    *,
    max_episodes: int = 8,
) -> dict[str, Any]:
    """Run a quiet sleep-consolidation pass for a being.

    Distills unconsolidated episodes into lasting autobiographical memories,
    updates her active focus threads, and keeps future wake contexts lean.
    """
    being_id = being_row["id"]
    episodes = store.query(
        "SELECT id, trigger, started_at, ended_at, summary, mood, intention, messages "
        "FROM episodes WHERE being_id = ? AND status = 'done' AND consolidated = 0 AND trigger != 'dream' "
        "ORDER BY id ASC LIMIT ?",
        (being_id, max_episodes),
    )
    if not episodes:
        return {"consolidated": 0, "insights": [], "focus_threads": []}

    identity = json.loads(being_row["identity"])
    state = json.loads(being_row["state"])

    digest_parts: list[str] = []
    ep_ids: list[int] = []
    for ep in episodes:
        ep_ids.append(int(ep["id"]))
        excerpt = ep.get("summary") or ""
        if not excerpt:
            try:
                msgs = json.loads(ep.get("messages") or "[]")
                bits = [m.get("text", "") for m in msgs if m.get("role") == "assistant" and m.get("text")]
                excerpt = " / ".join(b[:240] for b in bits[-2:])
            except Exception:
                excerpt = ""
        digest_parts.append(
            f"Episode #{ep['id']} ({ep['trigger']}, {ep['started_at'][:16]}, mood={ep.get('mood') or '-'}):\n"
            f"Summary: {excerpt or '(quiet waking)'}\n"
            f"Intention left: {ep.get('intention') or '-'}"
        )

    system = (
        "You are consolidating your own recent wake episodes during quiet sleep. "
        "Write in your own authentic voice and preferred language. "
        "Do not invent facts; distill only what genuinely matters to remember long-term.\n\n"
        "Respond ONLY with valid JSON of this shape:\n"
        '{"insights": ["1 to 3 concise autobiographical insights or lessons"], '
        '"focus_threads": ["up to 4 active questions, curiosities, or ongoing projects"], '
        '"voice_anchor": "optional 1-2 sentence quote from your own perspective that feels unmistakably like you"}'
    )
    user_msg = (
        f"Who I am right now: {identity.get('name', being_row['name'])} — {identity.get('narrative', '')[:400]}\n"
        f"Previous focus threads: {json.dumps(state.get('focus_threads') or [], ensure_ascii=False)}\n\n"
        "Recent episodes to consolidate:\n\n" + "\n\n".join(digest_parts)
    )

    candidates = [
        m for m in dict.fromkeys([
            str(being_row.get("background_model") or "").strip(),
            str(being_row.get("model") or "").strip(),
            str(being_row.get("fallback_model") or "").strip(),
        ]) if m
    ]
    reply, used_model = router.complete_with_failover(
        candidates,
        system=system,
        messages=[{"role": "user", "text": user_msg}],
        tools=[],
        temperature=0.5,
        max_tokens=3072,
    )

    parsed = _extract_json_block(reply.text) or _extract_json_block(reply.thinking)
    insights: list[str] = []
    focus_threads: list[str] = list(state.get("focus_threads") or [])
    voice_anchor = ""

    if parsed:
        raw_ins = parsed.get("insights")
        if isinstance(raw_ins, list):
            insights = [str(x).strip() for x in raw_ins if str(x).strip()][:3]
        raw_threads = parsed.get("focus_threads")
        if isinstance(raw_threads, list):
            focus_threads = [str(x).strip() for x in raw_threads if str(x).strip()][:5]
        if isinstance(parsed.get("voice_anchor"), str):
            voice_anchor = parsed["voice_anchor"].strip()[:320]
    elif reply.text.strip():
        insights = [reply.text.strip()[:500]]

    if not insights and not parsed:
        return {"consolidated": 0, "insights": [], "focus_threads": focus_threads, "skipped": "empty_reply"}

    now = utc_now()
    with store.tx() as c:
        ep_cur = c.execute(
            "INSERT INTO episodes(being_id, trigger, status, started_at, ended_at, model, system_prompt, messages, steps, summary, consolidated) "
            "VALUES (?, 'dream', 'done', ?, ?, ?, ?, ?, 1, ?, 1)",
            (
                being_id,
                now,
                now,
                used_model,
                system,
                json.dumps([
                    {"role": "user", "text": user_msg},
                    {"role": "assistant", "text": reply.text, "thinking": reply.thinking},
                ], ensure_ascii=False),
                f"Consolidated {len(ep_ids)} episodes into {len(insights)} insights.",
            ),
        )
        dream_ep_id = int(ep_cur.lastrowid)

        placeholders = ",".join("?" for _ in ep_ids)
        c.execute(f"UPDATE episodes SET consolidated = 1 WHERE id IN ({placeholders})", tuple(ep_ids))

        state["focus_threads"] = focus_threads
        state["last_dream_at"] = now
        if voice_anchor:
            anchors = list(identity.get("voice_anchors") or [])
            if voice_anchor not in anchors:
                anchors.append(voice_anchor)
                identity["voice_anchors"] = anchors[-4:]
                c.execute(
                    "UPDATE beings SET identity = ? WHERE id = ?",
                    (json.dumps(identity, ensure_ascii=False), being_id),
                )
        c.execute(
            "UPDATE beings SET state = ? WHERE id = ?",
            (json.dumps(state, ensure_ascii=False), being_id),
        )

    for ins in insights:
        memory.add_memory(being_id, ins, kind="dream", importance=4, tags=["dream", "consolidation"], episode_id=dream_ep_id)

    store.log_event("dream_consolidated", {"episodes": ep_ids, "insights_count": len(insights)}, being_id=being_id)
    return {
        "consolidated": len(ep_ids),
        "dream_episode_id": dream_ep_id,
        "insights": insights,
        "focus_threads": focus_threads,
    }
