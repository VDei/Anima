"""Hermes-style lightweight procedural skills stored in a being's personal room/skills/.

Skills are Markdown playbooks with simple YAML-like frontmatter (`name`, `summary`,
`triggers`, `tags`, `status`, `updated_at`). They are versioned into `.versions/` on
every update (never permanently deleted) and only surfaced in wake prompts when relevant
to the current conversation, trigger, or active focus threads.
"""

from __future__ import annotations

import hashlib
import os
import posixpath
import re
import stat
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ..core.habits import cut_short
from ..memory.recall import FILLERS, Question, question_words, word_stems
from ..store import utc_now

_SLUG_RE = re.compile(r"[a-z0-9](?:[a-z0-9_-]{0,62}[a-z0-9])?")
# Why she has woken up. A waking adds it to the text for which it looks for skills, so only a trigger may count on it.
WAKE_WORDS = {"creator", "schedule", "manual", "birth", "being", "peer", "briefing", "life", "checkin", "urgent", "signal"}
_LETTER = r"[a-z0-9\u00df-\u024f\u0400-\u04ff]"  # of a script that has spaces between words
MAX_SKILL_BYTES = 64_000


def skill_body_sha256(body: str) -> str:
    """Return the actual SHA-256 hex digest of a skill body (never trusts frontmatter metadata)."""
    return hashlib.sha256(str(body or "").encode("utf-8")).hexdigest()


def is_skill_path(rel_path: str, *, room_root: Path | None = None) -> bool:
    """Return True if `rel_path` targets `skills/` or `.versions/skills/` in any traversal or symlink form."""
    raw = str(rel_path or "").strip().replace("\\", "/")
    if not raw or "\x00" in raw:
        return False
    norm = posixpath.normpath(raw.lstrip("/"))
    if norm.casefold().startswith("room/"):
        norm = posixpath.normpath(norm[5:].lstrip("/"))
    low = norm.casefold()
    if low == "skills" or low.startswith("skills/"):
        return True
    if low == ".versions/skills" or low.startswith(".versions/skills/"):
        return True
    if room_root is not None:
        try:
            root_real = os.path.realpath(str(room_root))
            target_real = os.path.realpath(os.path.join(root_real, norm))
            for protected in (
                os.path.realpath(os.path.join(root_real, "skills")),
                os.path.realpath(os.path.join(root_real, ".versions", "skills")),
            ):
                t_cf = target_real.casefold()
                p_cf = protected.casefold()
                if t_cf == p_cf or t_cf.startswith(p_cf + os.sep):
                    return True
        except OSError:
            return False
    return False


def _validate_slug(slug: str) -> str:
    # Slugs identify files. Normalizing a room filename could instead
    # read, replace or archive a different playbook.
    if len(slug) > 64:
        raise ValueError("Skill slug exceeds 64 characters.")
    if not _SLUG_RE.fullmatch(slug):
        raise ValueError("Use lowercase ASCII letters and digits, with optional internal '-' or '_'.")
    return slug


def _head(lines: list[str]) -> dict[str, list[str]]:
    """What stands behind each key, and in the lines that go on with it: they are indented or begin with `- `, as below the `description: >-` of many a SKILL.md."""
    given: dict[str, list[str]] = {}
    key, margin = "", 0
    for ln in lines:
        depth = len(ln) - len(ln.lstrip())
        if key and (depth > margin or re.match(r"\s*-\s", ln)):
            given[key].append(ln)
        elif ":" in ln:
            key, margin = ln.partition(":")[0].strip().lower(), depth
            given[key] = [ln.partition(":")[2]]
    for _, *more in list(given.values()):  # what stands deeper counts where nothing else has this name: many have their triggers below `metadata:`
        given = {**_head(more), **given}
    return given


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
    for key, values in _head(lines[1:end_idx]).items():
        first, *more = (ln.strip() for ln in values)
        first = "" if (block := re.fullmatch(r"([|>])[-+\d]*(?:\s+#.*)?", first)) else first
        if key in ("triggers", "tags"):
            flat = (", " if block and block[1] == "|" else " ").join([first, *(ln for ln in more if not re.match(r"-\s", ln))])
            meta[key] = [x.strip(" \"'") for x in re.split(r"[,;]", flat.strip(" []")) if x.strip()]
            meta[key] += [ln.strip(" -\t\"'") for ln in more if re.match(r"-\s", ln)]  # one entry on each line
        else:
            meta[key] = first if key == "name" and first else " ".join(filter(None, [first, *more]))  # no name goes on in the next line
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
        given, inner = _parse_frontmatter(body)  # many models write the head of the file as well, as the format is known
        if inner.strip() and given.keys() & {"name", "summary", "description", "triggers", "tags"}:
            body, name, summary = inner.strip(), name or given.get("name", ""), summary or given.get("summary") or given.get("description", "")
            triggers, tags = triggers or given.get("triggers"), tags or given.get("tags")

        def opening(text: str) -> str:
            return cut_short(next((ln.strip().lstrip("#-* ") for ln in text.splitlines() if ln.strip()), ""), 180)

        # What an update does not name stays as it was, except for a summary that was only the first of the old steps.
        old, steps = _parse_frontmatter(target.read_text(encoding="utf-8", errors="replace")) if target.exists() else ({}, "")
        if old.get("summary") == opening(steps):
            del old["summary"]

        def _norm_list(val: list[str] | str | None) -> list[str]:
            if val is None:
                return []
            if isinstance(val, str):
                return [x.strip() for x in re.split(r"[,;]", val) if x.strip()][:16]
            return [str(x).strip() for x in val if str(x).strip()][:16]

        trig_list = _norm_list(old.get("triggers") if triggers in (None, "") else triggers)
        tag_list = _norm_list(old.get("tags") if tags in (None, "") else tags)
        title = str(name or old.get("name") or "").strip() or clean.replace("-", " ").replace("_", " ").title()
        summ = str(summary or old.get("summary") or "").strip() or opening(body)
        for what, text, room in (("name", title, 100), ("summary", summ, 240)):
            if len(text) > room:
                raise ValueError(f"The {what} has {len(text)} characters, and there is room for {room}. Nothing was saved.")
        meta = {
            "name": title,
            "summary": summ,
            "triggers": trig_list,
            "tags": tag_list,
            "status": "active",
            "updated_at": utc_now(),
        }
        rendered = _render_skill(meta, body)
        self._publish(clean, target, rendered)
        return {
            "slug": clean,
            "path": f"skills/{clean}.md",
            "body_sha256": skill_body_sha256(_parse_frontmatter(rendered)[1]),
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
                "body_sha256": skill_body_sha256(body),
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
            "body_sha256": skill_body_sha256(body),
            "content": body,
        }

    def find_relevant(self, query_text: str, *, limit: int = 3, min_score: float = 0.12) -> list[dict[str, Any]]:
        """Return up to `limit` active skills genuinely relevant to `query_text`.

        One of the triggers is enough, in any form. Otherwise the text must share a telling word with the description. A long
        text must share two, and so must one in a language whose fillers we do not know, where short words do not count.
        """
        text = str(query_text or "").lower()
        words = question_words(text)  # none in "C++", which can be a trigger all the same
        telling = [word for word in words if word not in FILLERS]
        said = {stem for word in telling for stem in word_stems(word)}
        known_language = len(words) < 4 or len(telling) < len(words) * 0.8
        scored: list[tuple[float, dict[str, Any]]] = []
        for sk in self.list_skills(include_archived=False):
            score = 0.0
            for trig in sk["triggers"]:
                tl = trig.lower().strip()
                parts = [word for word in question_words(tl) if word not in FILLERS]
                # A word may go on after a long trigger, as in languages that write words together, but not after a short one.
                as_it_is = rf"(?<!{_LETTER}){re.escape(tl)}" + (rf"(?!{_LETTER})" if len(tl) <= 4 else "")
                if tl and re.search(as_it_is, text) or parts and all(word_stems(word) & said for word in parts):
                    score += 0.65
            about = Question(" ".join([sk["slug"], sk["name"], sk["summary"], *sk["tags"]]))
            for word in about.words:
                if word not in WAKE_WORDS and word_stems(word) & said:
                    if known_language:
                        score += 0.2 if len(word) > 3 and len(telling) < 60 else 0.1
                    elif len(word) > 5:
                        score += 0.1
            if score >= min_score:
                item = dict(sk)
                item["relevance"] = round(min(1.0, score), 3)
                scored.append((score, item))

        scored.sort(key=lambda pair: pair[0], reverse=True)
        return [item for _, item in scored[:max(1, limit)]]
