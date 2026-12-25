"""Hermes-style lightweight procedural skills stored in a being's personal room/skills/.

Skills are Markdown playbooks with simple YAML-like frontmatter (`name`, `summary`,
`triggers`, `tags`, `status`, `updated_at`). They are versioned into `.versions/` on
every update (never permanently deleted) and only surfaced in wake prompts when relevant
to the current conversation, trigger, or active focus threads.
"""

from __future__ import annotations

import os
import re
import stat
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ..store import utc_now

_SLUG_RE = re.compile(r"[a-z0-9](?:[a-z0-9_-]{0,62}[a-z0-9])?")
_WORD_RE = re.compile(r"[a-zA-Z0-9\u0400-\u04ff]{2,}")
MAX_SKILL_BYTES = 64_000


def _validate_slug(slug: str) -> str:
    # Slugs identify files. Normalizing a room filename could instead
    # read, replace or archive a different playbook.
    if len(slug) > 64:
        raise ValueError("Skill slug exceeds 64 characters.")
    if not _SLUG_RE.fullmatch(slug):
        raise ValueError("Use lowercase ASCII letters and digits, with optional internal '-' or '_'.")
    return slug


def _tokenize(text: str) -> set[str]:
    return {m.group(0).lower() for m in _WORD_RE.finditer(text or "")}


def _trigrams(text: str) -> set[str]:
    cleaned = re.sub(r"\s+", " ", (text or "").lower()).strip()
    if len(cleaned) < 3:
        return {cleaned} if cleaned else set()
    return {cleaned[i:i + 3] for i in range(len(cleaned) - 2)}


def _parse_frontmatter(raw: str) -> tuple[dict[str, Any], str]:
    text = raw.lstrip("\ufeff")
    if not text.startswith("---\n") and not text.startswith("---\r\n"):
        return {}, text
    lines = text.splitlines()
    end_idx = -1
    for i in range(1, min(len(lines), 40)):
        if lines[i].strip() == "---":
            end_idx = i
            break
    if end_idx == -1:
        return {}, text
    meta: dict[str, Any] = {}
    for ln in lines[1:end_idx]:
        if ":" not in ln:
            continue
        k, v = ln.split(":", 1)
        k = k.strip().lower()
        v = v.strip()
        if k in ("triggers", "tags"):
            meta[k] = [x.strip() for x in re.split(r"[,;]", v) if x.strip()]
        else:
            meta[k] = v
    body = "\n".join(lines[end_idx + 1:]).lstrip("\n")
    return meta, body


def _clean_hdr(val: Any) -> str:
    return str(val or "").replace("\r", " ").replace("\n", " ").strip()


def _render_skill(meta: dict[str, Any], body: str) -> str:
    triggers = ", ".join(_clean_hdr(x) for x in (meta.get("triggers") or []) if _clean_hdr(x))
    tags = ", ".join(_clean_hdr(x) for x in (meta.get("tags") or []) if _clean_hdr(x))
    name = _clean_hdr(meta.get("name"))
    summary = _clean_hdr(meta.get("summary"))
    status = _clean_hdr(meta.get("status") or "active").lower()
    updated_at = _clean_hdr(meta.get("updated_at") or utc_now())
    header = [
        "---",
        f"name: {name}",
        f"summary: {summary}",
        f"triggers: {triggers}",
        f"tags: {tags}",
        f"status: {status}",
        f"updated_at: {updated_at}",
        "---",
        "",
    ]
    return "\n".join(header) + body.strip() + "\n"


class SkillManager:
    """Manage versioned procedural skills inside `<rooms_dir>/<being_id>/skills/`."""

    def __init__(self, rooms_dir: Path, being_id: str) -> None:
        rooms_root = Path(rooms_dir).resolve()
        bid = str(being_id or "").strip()
        if not bid or "/" in bid or "\\" in bid or bid in (".", ".."):
            raise ValueError("Invalid being_id for SkillManager.")
        candidate = (rooms_root / bid).resolve()
        if not candidate.is_relative_to(rooms_root) or candidate == rooms_root:
            raise ValueError("SkillManager room path escapes rooms_dir.")
        self.room_root = candidate
        self.skills_dir = self.room_root / "skills"
        self.versions_dir = self.room_root / ".versions" / "skills"

    def _assert_safe_dir(self, path: Path, *, create: bool) -> bool:
        """Check each directory name before using it or creating its child."""
        directory = self.room_root
        if create:
            directory.mkdir(parents=True, exist_ok=True)
        for part in path.relative_to(self.room_root).parts:
            directory = directory / part
            if directory.is_symlink():
                raise ValueError(f"Directory {part} cannot be a symlink.")
            if create:
                directory.mkdir(exist_ok=True)
            elif not directory.exists():
                return False
            if part not in os.listdir(directory.parent):
                raise ValueError(f"Skill directory name must match '{part}' exactly.")
            if not stat.S_ISDIR(os.lstat(directory).st_mode):
                raise ValueError(f"Directory {part} cannot be a symlink or non-directory.")
        if not path.resolve().is_relative_to(self.room_root):
            raise ValueError(f"Directory {path.name} escapes room_root.")
        return True

    def _safe_skill_path(self, clean: str, *, create: bool = True) -> Path:
        if not _SLUG_RE.fullmatch(clean):
            raise ValueError("Invalid skill slug.")
        exists = self._assert_safe_dir(self.skills_dir, create=create)
        if not exists:
            raise FileNotFoundError(f"No skill named '{clean}'.")
        target = self.skills_dir / f"{clean}.md"
        if target.exists() or target.is_symlink():
            # On case-insensitive volumes travel.md may resolve to an
            # ordinary note named Travel.md. Compare the stored spelling.
            if target.name not in os.listdir(self.skills_dir):
                raise ValueError("Skill filename must match its slug and extension exactly.")
            st = os.lstat(str(target))
            if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
                raise ValueError("Skill file cannot be a symlink or non-regular file.")
        resolved = target.resolve()
        if not resolved.is_relative_to(self.skills_dir.resolve()):
            raise ValueError("Skill path escapes skills directory.")
        return target

    def _archive_version(self, slug: str, target: Path) -> None:
        if not target.exists():
            return
        self._assert_safe_dir(self.versions_dir, create=True)
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        dest = self.versions_dir / f"{slug}.{stamp}.md"
        i = 1
        previous = target.read_bytes()
        while True:
            try:
                with dest.open("xb") as archive:
                    archive.write(previous)
                break
            except FileExistsError:
                dest = self.versions_dir / f"{slug}.{stamp}_{i}.md"
                i += 1

    def _publish(self, slug: str, target: Path, text: str) -> None:
        # Match the reader's limit including frontmatter. A failed write must
        # leave the last active playbook usable, even while archiving it.
        if len(text.encode("utf-8")) > MAX_SKILL_BYTES * 2:
            raise ValueError("Skill metadata exceeds the total file size limit.")
        fd, tmp = tempfile.mkstemp(dir=target.parent, prefix=".skill-")
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="") as out:
                out.write(text)
                out.flush()
                os.fsync(out.fileno())
            self._archive_version(slug, target)
            os.replace(tmp, target)
        finally:
            Path(tmp).unlink(missing_ok=True)

    def save_skill(
        self,
        slug: str,
        *,
        name: str = "",
        content: str = "",
        summary: str = "",
        triggers: list[str] | str | None = None,
        tags: list[str] | str | None = None,
    ) -> dict[str, Any]:
        clean = _validate_slug(slug)
        body = str(content or "").strip()
        if not body:
            raise ValueError("Skill content cannot be empty.")
        if len(body.encode("utf-8")) > MAX_SKILL_BYTES:
            raise ValueError(f"Skill content exceeds {MAX_SKILL_BYTES} byte limit.")

        target = self._safe_skill_path(clean)

        def _norm_list(val: list[str] | str | None) -> list[str]:
            if val is None:
                return []
            if isinstance(val, str):
                return [x.strip() for x in re.split(r"[,;]", val) if x.strip()][:16]
            return [str(x).strip() for x in val if str(x).strip()][:16]

        trig_list = _norm_list(triggers)
        tag_list = _norm_list(tags)
        title = str(name or "").strip() or clean.replace("-", " ").replace("_", " ").title()
        summ = str(summary or "").strip()
        if not summ:
            first_line = next((ln.strip().lstrip("#-* ") for ln in body.splitlines() if ln.strip()), "")
            summ = first_line[:180]
        meta = {
            "name": title[:100],
            "summary": summ[:240],
            "triggers": trig_list,
            "tags": tag_list,
            "status": "active",
            "updated_at": utc_now(),
        }
        self._publish(clean, target, _render_skill(meta, body))
        return {
            "slug": clean,
            "path": f"skills/{clean}.md",
            **meta,
        }

    def archive_skill(self, slug: str) -> dict[str, Any]:
        clean = _validate_slug(slug)
        target = self._safe_skill_path(clean)
        if not target.exists():
            raise FileNotFoundError(f"No skill named '{clean}'.")
        raw = target.read_text(encoding="utf-8", errors="replace")
        meta, body = _parse_frontmatter(raw)
        meta["status"] = "archived"
        meta["updated_at"] = utc_now()
        meta.setdefault("name", clean)
        self._publish(clean, target, _render_skill(meta, body))
        return {"slug": clean, "status": "archived", "path": f"skills/{clean}.md"}

    def list_skills(self, *, include_archived: bool = False) -> list[dict[str, Any]]:
        try:
            if not self._assert_safe_dir(self.skills_dir, create=False):
                return []
        except ValueError:
            return []
        out: list[dict[str, Any]] = []
        for path in sorted(self.skills_dir.glob("*.md")):
            if path.suffix != ".md" or not _SLUG_RE.fullmatch(path.stem):
                continue
            try:
                st = os.lstat(str(path))
                if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
                    continue
                if st.st_size > MAX_SKILL_BYTES * 2:
                    continue
                raw = path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            meta, body = _parse_frontmatter(raw)
            status = str(meta.get("status") or "active").lower()
            if not include_archived and status == "archived":
                continue
            slug = path.stem
            out.append({
                "slug": slug,
                "path": f"skills/{path.name}",
                "name": str(meta.get("name") or slug),
                "summary": str(meta.get("summary") or (body.splitlines()[0][:160] if body.splitlines() else "")),
                "triggers": list(meta.get("triggers") or []),
                "tags": list(meta.get("tags") or []),
                "status": status,
                "updated_at": str(meta.get("updated_at") or ""),
                "size_bytes": st.st_size,
            })
        out.sort(key=lambda x: x.get("updated_at") or "", reverse=True)
        return out

    def read_skill(self, slug: str) -> dict[str, Any]:
        clean = _validate_slug(slug)
        target = self._safe_skill_path(clean, create=False)
        if not target.exists():
            raise FileNotFoundError(f"No skill named '{clean}'.")
        raw = target.read_text(encoding="utf-8", errors="replace")
        meta, body = _parse_frontmatter(raw)
        return {
            "slug": clean,
            "path": f"skills/{clean}.md",
            "name": str(meta.get("name") or clean),
            "summary": str(meta.get("summary") or ""),
            "triggers": list(meta.get("triggers") or []),
            "tags": list(meta.get("tags") or []),
            "status": str(meta.get("status") or "active"),
            "updated_at": str(meta.get("updated_at") or ""),
            "content": body,
        }

    def find_relevant(self, query_text: str, *, limit: int = 3, min_score: float = 0.12) -> list[dict[str, Any]]:
        """Return up to `limit` active skills genuinely relevant to `query_text`."""
        q = str(query_text or "").strip()
        if not q:
            return []
        skills = self.list_skills(include_archived=False)
        if not skills:
            return []

        q_lower = q.lower()
        q_words = _tokenize(q)
        q_tris = _trigrams(q)
        scored: list[tuple[float, dict[str, Any]]] = []

        for sk in skills:
            score = 0.0
            # Direct trigger substring/word matches get highest priority
            for trig in sk.get("triggers") or []:
                tl = trig.lower().strip()
                if not tl:
                    continue
                if len(tl) <= 4:
                    matched = bool(re.search(rf"(?<![a-zA-Z0-9\u0400-\u04ff]){re.escape(tl)}(?![a-zA-Z0-9\u0400-\u04ff])", q_lower))
                else:
                    matched = tl in q_lower
                if matched:
                    score += 0.65
                else:
                    t_words = _tokenize(tl)
                    if t_words and (t_words & q_words):
                        score += 0.40 * (len(t_words & q_words) / len(t_words))

            meta_text = " ".join([
                sk.get("slug", ""),
                sk.get("name", ""),
                sk.get("summary", ""),
                " ".join(sk.get("tags") or []),
                " ".join(sk.get("triggers") or []),
            ])
            s_words = _tokenize(meta_text)
            if q_words and s_words:
                overlap = len(q_words & s_words)
                if overlap:
                    score += 0.35 * (overlap / max(1, min(len(q_words), len(s_words))))

            # Trigram similarity catches Cyrillic/English inflections (e.g. сервер/сервера)
            s_tris = _trigrams(meta_text)
            if q_tris and s_tris:
                tri_inter = len(q_tris & s_tris)
                if tri_inter >= 3:
                    jaccard = tri_inter / max(1, len(q_tris | s_tris))
                    score += 0.45 * min(1.0, jaccard * 3.0)

            if score >= min_score:
                item = dict(sk)
                item["relevance"] = round(min(1.0, score), 3)
                scored.append((score, item))

        scored.sort(key=lambda pair: pair[0], reverse=True)
        return [item for _, item in scored[:max(1, limit)]]
