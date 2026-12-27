"""Deterministic, read-only memory & notes graph linter for Anima.

Inspects a single being's knowledge base with zero LLM calls and zero mutations:
- Broken [[wikilinks]] (ignoring fenced/inline code spans, with typo suggestions)
- Orphan notes (0 links to/from other notes when >= 2 notes exist) & stale notes
- Near-duplicate active memories (bounded multilingual hybrid cosine, excludes superseded)
- Stale open caveats / low-confidence living mental models & aging positions

Surfaces compact, optional observations during sleep consolidation (`dreaming.py`),
via `list_notes(audit=true)`, and via `anima lint`.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from ..core.being import one_key
from ..store import Store
from .recall import _WORD_RE, _cosine, _parse_iso, _tokenize_hybrid, extract_wikilinks

DEFAULT_STALE_DAYS = 21
DEFAULT_CAVEAT_STALE_DAYS = 7
DEFAULT_POSITION_STALE_DAYS = 45
DEFAULT_DUP_THRESHOLD = 0.78
DEFAULT_MAX_MEMORIES = 200
MAX_COMPACT_CHARS = 1400


def _age_days(ts: str | None, now: datetime) -> float:
    dt = _parse_iso(ts)
    if dt is None:
        return 0.0
    return max(0.0, (now - dt).total_seconds() / 86400.0)


def _preview(text: str, limit: int = 90) -> str:
    flat = " ".join(str(text or "").split())
    if len(flat) <= limit:
        return flat
    return flat[: limit - 1].rstrip() + "…"


def _suggest_title(missing: str, existing_titles: list[tuple[str, Any]]) -> str:
    if not existing_titles:
        return ""
    m_vec = _tokenize_hybrid(missing)
    if not m_vec:
        return ""
    best_title = ""
    best_sim = 0.0
    for title, vector in existing_titles:
        sim = _cosine(m_vec, vector)
        if sim > best_sim:
            best_sim = sim
            best_title = title
    return best_title if best_sim >= 0.70 else ""


def lint_memory_graph(
    store: Store,
    being_id: str,
    *,
    now_utc: datetime | None = None,
    stale_days: int = DEFAULT_STALE_DAYS,
    caveat_stale_days: int = DEFAULT_CAVEAT_STALE_DAYS,
    position_stale_days: int = DEFAULT_POSITION_STALE_DAYS,
    dup_threshold: float = DEFAULT_DUP_THRESHOLD,
    max_memories: int = DEFAULT_MAX_MEMORIES,
) -> dict[str, Any]:
    """Run a read-only hygiene audit over one being's notes, memories, mental models, and positions."""
    now = now_utc or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)

    # 1. Notes graph: broken [[wikilinks]], orphans, stale notes
    notes = store.query(
        "SELECT title, content, created_at, updated_at FROM notes WHERE being_id = ? ORDER BY updated_at ASC",
        (being_id,),
    )
    title_by_low: dict[str, str] = {one_key(n["title"]): str(n["title"]) for n in notes}
    all_titles = [(str(n["title"]), _tokenize_hybrid(str(n["title"]))) for n in notes]

    outgoing_valid: dict[str, set[str]] = {low: set() for low in title_by_low}
    incoming_valid: dict[str, set[str]] = {low: set() for low in title_by_low}
    broken_links: list[dict[str, Any]] = []
    stale_notes: list[dict[str, Any]] = []

    for n in notes:
        src_title = str(n["title"])
        src_low = one_key(src_title)
        refs = extract_wikilinks(str(n.get("content") or ""))
        for target in refs:
            t_low = one_key(target)
            if not t_low or t_low == src_low:
                continue  # ignore self-links (not broken, also do not count as graph edges)
            if t_low in title_by_low:
                outgoing_valid[src_low].add(t_low)
                incoming_valid[t_low].add(src_low)
            else:
                broken_links.append({
                    "note": src_title,
                    "target": target,
                    "suggestion": _suggest_title(target, all_titles),
                })

        age = _age_days(n.get("updated_at") or n.get("created_at"), now)
        if age >= max(1, int(stale_days)):
            stale_notes.append({
                "title": src_title,
                "age_days": round(age, 1),
                "updated_at": str(n.get("updated_at") or ""),
            })

    orphan_notes: list[dict[str, Any]] = []
    connected_count = 0
    for n in notes:
        src_title = str(n["title"])
        src_low = one_key(src_title)
        degree = len(outgoing_valid[src_low]) + len(incoming_valid[src_low])
        if degree > 0:
            connected_count += 1
        elif len(notes) >= 2:
            age = _age_days(n.get("updated_at") or n.get("created_at"), now)
            orphan_notes.append({
                "title": src_title,
                "age_days": round(age, 1),
                "updated_at": str(n.get("updated_at") or ""),
            })

    orphan_notes.sort(key=lambda item: (-item["age_days"], item["title"].lower()))
    stale_notes.sort(key=lambda item: (-item["age_days"], item["title"].lower()))

    # 2. Active memories: bounded near-duplicate detection (never touches superseded/archived)
    mem_counts = store.query_one(
        "SELECT "
        "  SUM(CASE WHEN archived = 0 AND superseded_by IS NULL THEN 1 ELSE 0 END) AS active_n, "
        "  SUM(CASE WHEN archived = 0 AND superseded_by IS NOT NULL THEN 1 ELSE 0 END) AS sup_n "
        "FROM memories WHERE being_id = ?",
        (being_id,),
    ) or {}
    active_memories_count = int(mem_counts.get("active_n") or 0)
    superseded_memories_count = int(mem_counts.get("sup_n") or 0)

    mem_rows = store.query(
        "SELECT id, kind, content, importance, created_at FROM memories "
        "WHERE being_id = ? AND archived = 0 AND superseded_by IS NULL "
        "ORDER BY id DESC LIMIT ?",
        (being_id, max(10, int(max_memories))),
    )
    vec_items: list[tuple[int, str, Any]] = []
    for r in mem_rows:
        content = str(r.get("content") or "").strip()
        if len(content) < 24:
            continue
        words = set(_WORD_RE.findall(content.lower()))
        if len(words) < 4:
            continue
        vec_items.append((int(r["id"]), content, _tokenize_hybrid(content)))

    raw_dups: list[dict[str, Any]] = []
    thresh = max(0.5, min(0.99, float(dup_threshold)))
    n_vecs = len(vec_items)
    for i in range(n_vecs):
        id_a, txt_a, vec_a = vec_items[i]
        for j in range(i + 1, n_vecs):
            id_b, txt_b, vec_b = vec_items[j]
            sim = _cosine(vec_a, vec_b)
            if sim >= thresh:
                older_id, older_txt, newer_id, newer_txt = (
                    (id_b, txt_b, id_a, txt_a) if id_b < id_a else (id_a, txt_a, id_b, txt_b)
                )
                raw_dups.append({
                    "older_id": older_id,
                    "newer_id": newer_id,
                    "similarity": round(sim, 3),
                    "older_preview": _preview(older_txt, 85),
                    "newer_preview": _preview(newer_txt, 85),
                })

    raw_dups.sort(key=lambda d: (-d["similarity"], -d["newer_id"], -d["older_id"]))
    duplicate_memories: list[dict[str, Any]] = []
    seen_per_id: dict[int, int] = {}
    for pair in raw_dups:
        o_id, n_id = pair["older_id"], pair["newer_id"]
        if seen_per_id.get(o_id, 0) >= 2 or seen_per_id.get(n_id, 0) >= 2:
            continue
        duplicate_memories.append(pair)
        seen_per_id[o_id] = seen_per_id.get(o_id, 0) + 1
        seen_per_id[n_id] = seen_per_id.get(n_id, 0) + 1
        if len(duplicate_memories) >= 8:
            break

    # 3. Mental models: stale open caveats & stale low-confidence models
    mm_rows = store.query(
        "SELECT subject, summary, caveat, confidence, evidence_count, updated_at "
        "FROM mental_models WHERE being_id = ? ORDER BY updated_at ASC",
        (being_id,),
    )
    stale_caveats: list[dict[str, Any]] = []
    for m in mm_rows:
        age = _age_days(m.get("updated_at"), now)
        caveat = str(m.get("caveat") or "").strip()
        conf = float(m.get("confidence") if m.get("confidence") is not None else 0.7)
        if caveat and age >= max(1, int(caveat_stale_days)):
            stale_caveats.append({
                "subject": str(m["subject"]),
                "caveat": _preview(caveat, 120),
                "confidence": round(conf, 2),
                "age_days": round(age, 1),
                "reason": "open_caveat",
            })
        elif conf < 0.55 and age >= max(1, int(stale_days)):
            stale_caveats.append({
                "subject": str(m["subject"]),
                "caveat": "",
                "confidence": round(conf, 2),
                "age_days": round(age, 1),
                "reason": "low_confidence_stale",
            })
    stale_caveats.sort(key=lambda item: (-item["age_days"], item["subject"].lower()))

    # 4. Positions: stale low-confidence or very old unreviewed stances
    pos_rows = store.query(
        "SELECT topic, stance, confidence, updated_at FROM positions WHERE being_id = ? ORDER BY updated_at ASC",
        (being_id,),
    )
    stale_positions: list[dict[str, Any]] = []
    for p in pos_rows:
        age = _age_days(p.get("updated_at"), now)
        conf = float(p.get("confidence") if p.get("confidence") is not None else 0.65)
        if (conf < 0.60 and age >= max(1, int(stale_days))) or age >= max(1, int(position_stale_days)):
            stale_positions.append({
                "topic": str(p["topic"]),
                "confidence": round(conf, 2),
                "age_days": round(age, 1),
            })
    stale_positions.sort(key=lambda item: (-item["age_days"], item["topic"].lower()))

    issue_count = (
        len(broken_links)
        + len(orphan_notes)
        + len(stale_notes)
        + len(duplicate_memories)
        + len(stale_caveats)
        + len(stale_positions)
    )

    return {
        "being_id": being_id,
        "stats": {
            "total_notes": len(notes),
            "connected_notes": connected_count,
            "active_memories": active_memories_count,
            "superseded_memories": superseded_memories_count,
            "mental_models": len(mm_rows),
            "positions": len(pos_rows),
        },
        "issue_count": issue_count,
        "broken_links": broken_links,
        "orphan_notes": orphan_notes,
        "stale_notes": stale_notes,
        "duplicate_memories": duplicate_memories,
        "stale_caveats": stale_caveats,
        "stale_positions": stale_positions,
    }


def format_lint_summary_line(report: dict[str, Any]) -> str:
    """One-line summary for lightweight tool footers (empty string if completely clean)."""
    if not report or int(report.get("issue_count") or 0) <= 0:
        return ""
    bits: list[str] = []
    if report.get("broken_links"):
        bits.append(f"{len(report['broken_links'])} broken [[wikilink(s)]]")
    if report.get("orphan_notes"):
        bits.append(f"{len(report['orphan_notes'])} orphan note(s)")
    if report.get("duplicate_memories"):
        bits.append(f"{len(report['duplicate_memories'])} near-duplicate memory pair(s)")
    if report.get("stale_caveats"):
        bits.append(f"{len(report['stale_caveats'])} stale caveat(s)/model(s)")
    if report.get("stale_notes"):
        bits.append(f"{len(report['stale_notes'])} stale note(s)")
    if report.get("stale_positions"):
        bits.append(f"{len(report['stale_positions'])} aging position(s)")
    return ", ".join(bits)


def format_lint_report(report: dict[str, Any], *, compact: bool = False) -> str:
    """Render a lint report as either a compact dreaming prompt block or a full readable report."""
    if int(report.get("issue_count") or 0) <= 0:
        if compact:
            return ""
        st = report.get("stats") or {}
        return (
            f"Memory & notes graph is clean "
            f"({st.get('connected_notes', 0)}/{st.get('total_notes', 0)} notes linked, "
            f"{st.get('active_memories', 0)} active / {st.get('superseded_memories', 0)} superseded memories, "
            f"{st.get('mental_models', 0)} mental models)."
        )

    lines: list[str] = []
    if not compact:
        st = report.get("stats") or {}
        lines.append(
            f"## Memory & Notes Graph Hygiene "
            f"({st.get('connected_notes', 0)}/{st.get('total_notes', 0)} notes linked | "
            f"{st.get('active_memories', 0)} active / {st.get('superseded_memories', 0)} superseded memories | "
            f"{st.get('mental_models', 0)} mental models)"
        )

    broken = report.get("broken_links") or []
    if broken:
        cap = 5 if compact else 15
        items = []
        for b in broken[:cap]:
            hint = f" (did you mean [[{b['suggestion']}]]?)" if b.get("suggestion") else ""
            items.append(f"[[{b['note']}]] -> [[{b['target']}]]{hint}")
        extra = f" (+{len(broken) - cap} more)" if len(broken) > cap else ""
        lines.append("- Broken [[wikilinks]]: " + "; ".join(items) + extra)

    orphans = report.get("orphan_notes") or []
    if orphans:
        cap = 5 if compact else 12
        items = [f"[[{o['title']}]] ({int(o['age_days'])}d)" for o in orphans[:cap]]
        extra = f" (+{len(orphans) - cap} more)" if len(orphans) > cap else ""
        lines.append("- Orphan notes (no links in/out): " + ", ".join(items) + extra)

    stale_n = report.get("stale_notes") or []
    if stale_n:
        cap = 4 if compact else 10
        items = [f"[[{s['title']}]] ({int(s['age_days'])}d)" for s in stale_n[:cap]]
        extra = f" (+{len(stale_n) - cap} more)" if len(stale_n) > cap else ""
        lines.append("- Stale notes (long untouched): " + ", ".join(items) + extra)

    dups = report.get("duplicate_memories") or []
    if dups:
        cap = 3 if compact else 8
        if compact:
            items = [
                f"#{d['older_id']}~#{d['newer_id']} ({int(d['similarity'] * 100)}%: \"{d['newer_preview'][:55]}\")"
                for d in dups[:cap]
            ]
            lines.append("- Near-duplicate active memories (consider consolidating via `supersedes_id`): " + "; ".join(items))
        else:
            lines.append("- Near-duplicate active memories (to keep only the newer one, `remember` it word for word as in `recall`, with supersedes_id=<older_id>):")
            for d in dups[:cap]:
                lines.append(
                    f"  - #{d['older_id']} ~ #{d['newer_id']} ({int(d['similarity'] * 100)}%): "
                    f"\"{d['older_preview']}\" vs \"{d['newer_preview']}\""
                )

    caveats = report.get("stale_caveats") or []
    if caveats:
        cap = 4 if compact else 10
        items = []
        for c in caveats[:cap]:
            if c.get("caveat"):
                items.append(f"{c['subject']} ({int(c['age_days'])}d, caveat: \"{c['caveat'][:70]}\")")
            else:
                items.append(f"{c['subject']} ({int(c['age_days'])}d, conf {int(c['confidence'] * 100)}%)")
        extra = f" (+{len(caveats) - cap} more)" if len(caveats) > cap else ""
        lines.append("- Stale open caveats / low-confidence mental models: " + "; ".join(items) + extra)

    stale_p = report.get("stale_positions") or []
    if stale_p:
        cap = 3 if compact else 8
        items = [f"'{p['topic']}' ({int(p['age_days'])}d, conf {int(p['confidence'] * 100)}%)" for p in stale_p[:cap]]
        extra = f" (+{len(stale_p) - cap} more)" if len(stale_p) > cap else ""
        lines.append("- Aging/low-confidence positions: " + ", ".join(items) + extra)

    out = "\n".join(lines)
    if compact and len(out) > MAX_COMPACT_CHARS:
        out = out[: MAX_COMPACT_CHARS - 1].rstrip() + "…"
    return out
