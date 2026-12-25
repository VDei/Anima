"""Sleep consolidation ('Dreaming'): distills older episodes into autobiographical memory."""

from __future__ import annotations

import json
import re
from typing import Any

from ..core.charter import delivered_creator_messages
from ..providers.router import ModelRouter
from ..store import Store, utc_now
from .lint import format_lint_report, lint_memory_graph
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
    life_partner_mode: bool = True,
) -> dict[str, Any]:
    """Run a quiet sleep-consolidation pass for a being.

    Distills unconsolidated episodes into lasting autobiographical memories,
    updates her active focus threads, and keeps future wake contexts lean.
    """
    being_id = being_row["id"]
    episodes = store.query(
        "SELECT id, trigger, started_at, ended_at, summary, mood, intention, messages, habit_eligible "
        "FROM episodes WHERE being_id = ? AND status = 'done' AND consolidated = 0 AND trigger != 'dream' "
        "ORDER BY id ASC LIMIT ?",
        (being_id, max_episodes),
    )
    if not episodes:
        return {"consolidated": 0, "insights": [], "focus_threads": []}

    # DREAM still consolidates autobiographical memories. Do not infer a
    # creator profile from a digest that includes opted-out conversation.
    life_partner_mode = life_partner_mode and all(ep["habit_eligible"] for ep in episodes)
    identity = json.loads(being_row["identity"])
    state = json.loads(being_row["state"])

    digest_parts: list[str] = []
    ep_ids: list[int] = []
    for ep in episodes:
        ep_ids.append(int(ep["id"]))
        excerpt = str(ep.get("summary") or "").strip()
        try:
            ep_msgs = json.loads(ep.get("messages") or "[]")
            if not isinstance(ep_msgs, list):
                ep_msgs = []
        except Exception:
            ep_msgs = []
        sent_texts = delivered_creator_messages(store, being_id, int(ep["id"]))
        if not excerpt or excerpt == "Quiet waking.":
            bits = [m.get("text", "") for m in ep_msgs if isinstance(m, dict) and m.get("role") == "assistant" and m.get("text")]
            if bits:
                excerpt = " / ".join(b[:240] for b in bits[-2:])
            elif sent_texts:
                excerpt = " / ".join(t[:600] for t in sent_texts[-2:])
        extra_replies = [t for t in sent_texts if t not in excerpt]
        replies_line = ""
        if extra_replies:
            joined = " / ".join(extra_replies[-2:])
            if len(joined) > 600:
                joined = joined[:597].rstrip() + "…"
            replies_line = f"\nCreator replies: {joined}"
        digest_parts.append(
            f"Episode #{ep['id']} ({ep['trigger']}, {ep['started_at'][:16]}, mood={ep.get('mood') or '-'}):\n"
            f"Summary: {excerpt or '(quiet waking)'}{replies_line}\n"
            f"Intention left: {ep.get('intention') or '-'}"
        )

    existing_models = store.query(
        "SELECT subject, summary, caveat, confidence, evidence_count FROM mental_models "
        "WHERE being_id = ? ORDER BY updated_at DESC LIMIT 16",
        (being_id,),
    )
    habit_row = store.query_one("SELECT profile FROM creator_habits WHERE being_id = ?", (being_id,))
    existing_habit_profile: dict[str, Any] = {}
    if life_partner_mode and habit_row:
        try:
            existing_habit_profile = json.loads(habit_row.get("profile") or "{}")
        except Exception:
            existing_habit_profile = {}

    lint_report: dict[str, Any] = {"issue_count": 0}
    lint_block = ""
    try:
        lint_report = lint_memory_graph(store, being_id)
        lint_block = format_lint_report(lint_report, compact=True)
    except Exception:
        lint_block = ""

    cfg = getattr(router, "config", None)
    if cfg is not None:
        cfg.refresh()
        life_partner_mode = life_partner_mode and cfg.life_partner_mode
        if not life_partner_mode:
            existing_habit_profile = {}
    system = (
        "You are consolidating your own recent wake episodes during quiet sleep. "
        "Write in your own authentic voice and preferred language. "
        "Do not invent facts; distill only what genuinely matters to remember long-term.\n\n"
        "Respond ONLY with valid JSON of this shape:\n"
        '{"insights": ["1 to 3 concise autobiographical insights or lessons"], '
        '"focus_threads": ["up to 4 active questions, curiosities, or ongoing projects"], '
        '"mental_models": [{"subject": "person, project, or concept (2-40 chars)", "summary": "concise evolving synthesis of what you have learned (1-3 sentences)", "caveat": "optional short open check, uncertainty, or boundary condition (empty string if none)", "confidence": 0.8}], '
        + ('"creator_profile": {"routines": ["optional observed daily/weekly habits"], "preferences": ["optional communication or life preferences"], "life_priorities": ["optional ongoing life priorities/projects"], "open_hypotheses": ["optional tentative hypotheses to verify gently"]}, ' if life_partner_mode else '')
        + '"voice_anchor": "optional 1-2 sentence quote from your own perspective that feels unmistakably like you"}'
    )
    mm_lines = (
        "\n".join(
            f"- {m['subject']} ({int(float(m['confidence'])*100)}%, {m['evidence_count']}x): {m['summary']}"
            + (f" [Open check / caveat: {m['caveat']}]" if (m.get("caveat") or "").strip() else "")
            for m in existing_models
        )
        if existing_models
        else "(none yet)"
    )
    lint_section = (
        f"\n\nMemory & notes graph hygiene (optional observations — resolve open caveats in mental_models "
        f"or add a cleanup thread only if genuinely worthwhile):\n{lint_block}"
        if lint_block
        else ""
    )
    habit_section = (
        f"\nCurrent creator life & habit profile (dialectical — refine or omit if unchanged): "
        f"{json.dumps(existing_habit_profile, ensure_ascii=False)}"
        if existing_habit_profile
        else ""
    )
    user_msg = (
        f"Who I am right now: {identity.get('name', being_row['name'])} — {identity.get('narrative', '')[:400]}\n"
        f"Previous focus threads: {json.dumps(state.get('focus_threads') or [], ensure_ascii=False)}\n"
        f"Current mental models (refine if new episodes deepened or changed them; omit unchanged ones):\n{mm_lines}"
        f"{habit_section}"
        f"{lint_section}\n\n"
        "Recent episodes to consolidate:\n\n" + "\n\n".join(digest_parts)
    )

    roles = store.query_one(
        "SELECT model, background_model, fallback_model FROM beings WHERE id=?", (being_id,),
    ) or being_row
    candidates = [
        m for m in dict.fromkeys([
            str(roles.get("background_model") or "").strip(),
            str(roles.get("model") or "").strip(),
            str(roles.get("fallback_model") or "").strip(),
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
    mental_models_in: list[dict[str, Any]] = []
    creator_profile_in: dict[str, Any] = {}
    voice_anchor = ""

    if parsed:
        raw_ins = parsed.get("insights")
        if isinstance(raw_ins, list):
            insights = [str(x).strip() for x in raw_ins if str(x).strip()][:3]
        raw_threads = parsed.get("focus_threads")
        if isinstance(raw_threads, list):
            focus_threads = [str(x).strip() for x in raw_threads if str(x).strip()][:5]
        raw_mm = parsed.get("mental_models")
        if isinstance(raw_mm, list):
            for item in raw_mm[:4]:
                if isinstance(item, dict):
                    subj = str(item.get("subject") or "").strip()[:80]
                    summ = str(item.get("summary") or "").strip()[:800]
                    caveat = str(item.get("caveat") or "").strip()[:240]
                    if subj and summ:
                        try:
                            conf = max(0.0, min(1.0, float(item.get("confidence", 0.7))))
                        except (TypeError, ValueError):
                            conf = 0.7
                        mental_models_in.append({"subject": subj, "summary": summ, "caveat": caveat, "confidence": conf})
        if isinstance(parsed.get("creator_profile"), dict):
            creator_profile_in = parsed["creator_profile"]
        if isinstance(parsed.get("voice_anchor"), str):
            voice_anchor = parsed["voice_anchor"].strip()[:320]
    elif reply.text.strip():
        insights = [reply.text.strip()[:500]]

    if not insights and not mental_models_in and not parsed:
        return {"consolidated": 0, "insights": [], "focus_threads": focus_threads, "mental_models": [], "skipped": "empty_reply"}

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
        for mm in mental_models_in:
            c.execute(
                "INSERT INTO mental_models(being_id, subject, summary, caveat, confidence, evidence_count, created_at, updated_at, episode_id) "
                "VALUES (?, ?, ?, ?, ?, 1, ?, ?, ?) "
                "ON CONFLICT(being_id, subject) DO UPDATE SET "
                "  summary = excluded.summary, "
                "  caveat = excluded.caveat, "
                "  confidence = excluded.confidence, "
                "  evidence_count = mental_models.evidence_count + 1, "
                "  updated_at = excluded.updated_at, "
                "  episode_id = excluded.episode_id",
                (being_id, mm["subject"], mm["summary"], mm.get("caveat", ""), mm["confidence"], now, now, dream_ep_id),
            )

    for ins in insights:
        memory.add_memory(being_id, ins, kind="dream", importance=4, tags=["dream", "consolidation"], episode_id=dream_ep_id)

    # Settings can change while the provider is consolidating a dream.
    if cfg is not None:
        cfg.refresh()
    if life_partner_mode and creator_profile_in and cfg is not None and cfg.life_partner_mode:
        try:
            merged_prof = dict(existing_habit_profile)
            for k, cap in (("routines", 6), ("preferences", 6), ("life_priorities", 6), ("open_hypotheses", 4)):
                if k not in creator_profile_in:
                    continue
                raw_v = creator_profile_in.get(k)
                if isinstance(raw_v, list):
                    cleaned = [str(x).strip()[:200] for x in raw_v if str(x).strip()]
                    if cleaned or k == "open_hypotheses":
                        merged_prof[k] = list(dict.fromkeys(cleaned))[:cap]
            if merged_prof:
                with store.tx() as c:
                    cfg.refresh()
                    if cfg.life_partner_mode:
                        c.execute(
                            "INSERT INTO creator_habits(being_id, telemetry, profile, updated_at) VALUES (?, '{}', ?, ?) "
                            "ON CONFLICT(being_id) DO UPDATE SET profile = excluded.profile, updated_at = excluded.updated_at",
                            (being_id, json.dumps(merged_prof, ensure_ascii=False), now),
                        )
        except Exception:
            pass

    store.log_event(
        "dream_consolidated",
        {
            "episodes": ep_ids,
            "insights_count": len(insights),
            "mental_models_count": len(mental_models_in),
            "lint_issues": int(lint_report.get("issue_count") or 0),
        },
        being_id=being_id,
    )
    return {
        "consolidated": len(ep_ids),
        "dream_episode_id": dream_ep_id,
        "insights": insights,
        "focus_threads": focus_threads,
        "mental_models": mental_models_in,
        "lint_issues": int(lint_report.get("issue_count") or 0),
    }
