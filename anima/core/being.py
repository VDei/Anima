"""Being helpers, identity management, and personal workspace ('room')."""

from __future__ import annotations

import codecs
import itertools
import json
import os
import re
import shutil
import tempfile
import uuid
from pathlib import Path
from typing import Any

from ..config import Config
from ..store import Store, utc_now
from .charter import DEFAULT_VOICE_SEED, draw_inclinations

_SAFE_NAME_RE = re.compile(r"[^a-zA-Z0-9._\-/ ]+")


def in_this_home(rooms_dir: Path, word: str) -> str:
    """The whole path of a file in a room, also behind `--db=`. If the home was moved or copied since it was saved, the file in the same room here is meant."""
    before, equals, path = str(word).rpartition("=")
    for name in re.finditer(r"[/\\]rooms[/\\]", path) if os.path.isabs(path) else ():
        if os.path.isfile(here := os.path.join(os.path.realpath(rooms_dir), path[name.end():])):
            return f"{before}{equals}{here}"
    return word


def make_being_id(prefix: str = "being") -> str:
    return f"{prefix}-{uuid.uuid4().hex[:8]}"


def one_apostrophe(name: str) -> str:
    """Each keyboard has another one for Мар'яна, and a model writes what it likes."""
    return re.sub("[\u2019\u02bc\u2018`\u00b4]", "'", name)


# What she held before, and with which reason her present view has begun.
POSITION_HISTORY = """(SELECT h.stance FROM position_history h WHERE h.position_id = positions.id AND h.stance != positions.stance ORDER BY h.id DESC LIMIT 1) AS held_before,
(SELECT h.change_reason FROM position_history h WHERE h.position_id = positions.id AND h.id > (
    SELECT MAX(o.id) FROM position_history o WHERE o.position_id = positions.id AND o.stance != positions.stance) ORDER BY h.id LIMIT 1) AS changed_by"""


def one_key(name: str) -> str:
    """The same for each way to write a name or a title: with another first letter, or with another apostrophe."""
    return one_apostrophe(str(name or "")).strip().casefold()  # SQLite's built-in lower() only handles ASCII


def resolve_being(store: Store, ref: str) -> dict[str, Any] | None:
    """An exact ID always wins. A display name is usable only if unambiguous."""
    exact = store.query_one("SELECT * FROM beings WHERE id=?", (ref,))
    if exact:
        return exact
    matches = [row for row in store.query("SELECT * FROM beings") if one_key(row["name"]) == one_key(ref)]
    return matches[0] if len(matches) == 1 else None


def recover_model_default(store: Store, config: Config) -> None:
    """Resolve a crash between replacing config.json and committing the residents."""
    marker = config.home / ".model-change.json"
    if not marker.exists():
        return
    with store.tx():
        config.refresh()
        if not marker.exists():  # the writer finished while we waited
            return
        data = json.loads(marker.read_text(encoding="utf-8"))
        key = data["setting"]
        if key not in ("default_model", "background_model", "fallback_model"):
            raise ValueError("Invalid pending model setting")
        if store.kv_get("model_change") != data["id"] and getattr(config, key) == data["target"]:
            def undo(cfg: Config) -> None:
                if getattr(cfg, key) == data["target"]:
                    setattr(cfg, key, data["previous"])

            result = config.mutate(undo)
            if not result["ok"]:
                raise OSError(result["error"])
        marker.unlink(missing_ok=True)


def save_model_default(store: Store, config: Config, setting: str, target: str) -> None:
    """Called under the same SQLite write lock as the resident updates."""
    nonce = uuid.uuid4().hex
    store.kv_set("model_change", nonce)

    def save(cfg: Config) -> None:
        change = {"id": nonce, "setting": setting, "previous": getattr(cfg, setting), "target": target}
        fd, tmp = tempfile.mkstemp(prefix=".model-", dir=cfg.home)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as out:
                json.dump(change, out)
                out.flush()
                os.fsync(out.fileno())
            os.replace(tmp, cfg.home / ".model-change.json")
        finally:
            Path(tmp).unlink(missing_ok=True)
        setattr(cfg, setting, target)

    result = config.mutate(save)
    if not result["ok"]:
        raise OSError(result["error"])


def create_being_record(
    store: Store,
    *,
    name: str,
    model: str,
    background_model: str = "",
    fallback_model: str = "",
    kind: str = "primary",
    parent_id: str | None = None,
    voice_seed: str | None = None,
    birth_wish: str = "",
) -> dict[str, Any]:
    being_id = "primary" if kind == "primary" and not store.query_one("SELECT id FROM beings WHERE id = 'primary'") else make_being_id(kind)
    name = " ".join(name.split())  # with a line break it could look like the head of a letter
    now = utc_now()
    identity: dict[str, Any] = {
        "name": name,
        "narrative": "",
        "voice": voice_seed if voice_seed is not None else (DEFAULT_VOICE_SEED if kind == "primary" else ""),
        "values": [],
        "rules": [],
        "languages": "",
        "inclinations": draw_inclinations(),
        "voice_anchors": [],
        "birth_wish": birth_wish,
    }
    state: dict[str, Any] = {
        "mood": "awakening",
        "intention": "",
        "focus_threads": [],
        "active_episode_id": None,
        "birth_done": False,
    }
    with store.tx() as c:
        c.execute(
            "INSERT INTO beings(id, name, kind, parent_id, created_at, status, model, background_model, fallback_model, identity, state, next_wake_at) "
            "VALUES (?, ?, ?, ?, ?, 'sleeping', ?, ?, ?, ?, ?, ?)",
            (
                being_id,
                name,
                kind,
                parent_id,
                now,
                model,
                background_model,
                fallback_model,
                json.dumps(identity, ensure_ascii=False),
                json.dumps(state, ensure_ascii=False),
                now,
            ),
        )
        c.execute(
            "INSERT INTO identity_history(being_id, episode_id, section, identity_snapshot, created_at) "
            "VALUES (?, NULL, 'birth', ?, ?)",
            (being_id, json.dumps(identity, ensure_ascii=False), now),
        )
    store.log_event("being_created", {"being_id": being_id, "name": name, "kind": kind, "model": model}, being_id=being_id)
    row = store.query_one("SELECT * FROM beings WHERE id = ?", (being_id,))
    assert row is not None
    return row


def update_being_identity(
    store: Store,
    being_id: str,
    *,
    section: str,
    value: Any,
    episode_id: int | None = None,
) -> dict[str, Any]:
    # Read, validate and save the entire identity under one write lock.
    # A simultaneous edit must neither claim the same name nor undo a rename.
    with store.tx() as c:
        row = store.query_one("SELECT * FROM beings WHERE id = ?", (being_id,))
        if not row:
            raise ValueError(f"Unknown being: {being_id}")
        identity = json.loads(row["identity"])
        new_name = row["name"]

        valid_sections = {"name", "narrative", "voice", "tts_voice", "values", "rules", "languages", "voice_anchor"}
        if section not in valid_sections:
            raise ValueError(f"Unknown self section '{section}'. Allowed: {', '.join(sorted(valid_sections))}")

        cleaned = " ".join(str(value).split()) if section == "name" else str(value).strip()
        room = {"name": 64, "voice_anchor": 320}.get(section, 2000)
        if section in ("values", "rules"):
            items = value if isinstance(value, list) else [ln.strip(" -•\t") for ln in cleaned.splitlines()]
            items = [str(x).strip() for x in items if str(x).strip()]
            if len(items) > 12:
                raise ValueError(f"These are {len(items)} {section}, and there is room for 12. Nothing was changed.")
            identity[section] = items
        elif len(cleaned) > room:
            raise ValueError(f"Your text has {len(cleaned):,} characters, and '{section}' has room for {room:,}. Nothing was changed.")
        elif section == "name":
            if not cleaned:
                raise ValueError("Name cannot be empty")
            if any(one["id"] != being_id and one_key(one["name"]) == one_key(cleaned) for one in store.query("SELECT id, name FROM beings")):
                raise ValueError(f"Somebody here is called '{cleaned}' already, and nobody could tell the two of you apart. Nothing was changed. Choose another name.")
            identity["name"] = cleaned
            new_name = cleaned
        elif section == "voice_anchor":
            if not cleaned:
                raise ValueError("A voice anchor cannot be empty")
            identity["voice_anchors"] = [*(identity.get("voice_anchors") or []), cleaned][-4:]
        elif section == "tts_voice" and cleaned:  # empty: the voice of the home
            from ..tts import CHIRP3_VOICES, normalize_voice_name

            identity[section] = normalize_voice_name(cleaned, default="")
            if not identity[section]:
                raise ValueError(f"There is no voice '{cleaned}'. Nothing was changed. The voices are {', '.join(CHIRP3_VOICES)}.")
        else:
            identity[section] = cleaned

        snap = json.dumps(identity, ensure_ascii=False)
        now = utc_now()
        c.execute("UPDATE beings SET name = ?, identity = ? WHERE id = ?", (new_name, snap, being_id))
        c.execute(
            "INSERT INTO identity_history(being_id, episode_id, section, identity_snapshot, created_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (being_id, episode_id, section, snap, now),
        )
    store.log_event("identity_updated", {"section": section, "name": new_name}, being_id=being_id)
    return identity


def keep_version(folder: Path, name: str, data: bytes) -> None:
    """Keep what a file holds before it changes. A second change within the same second gets a number."""
    folder.mkdir(parents=True, exist_ok=True)
    name = name.encode()[-200:].decode(errors="ignore")  # no usual disk takes a name of more than 255 bytes
    stamp = utc_now().replace(":", "").replace("-", "")
    for n in itertools.count():
        try:
            with (folder / f"{stamp}_{name}{f'.{n}' if n else ''}").open("xb") as out:
                out.write(data)
            return
        except FileExistsError:
            pass


class BeingRoom:
    """Personal workspace directory on disk for a being (safe path containment, versioned overwrites)."""

    MAX_FILE_BYTES = 512_000
    NO_TEXT = frozenset(".pdf .docx .doc .odt .xlsx .xls .ods .pptx .ppt .odp .epub .zip .png .jpg .jpeg .webp .gif".split())

    def __init__(self, rooms_root: Path, being_id: str) -> None:
        self.root = (rooms_root / being_id).resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        self.history_dir = self.root / ".versions"

    def _safe_path(self, rel_path: str) -> Path:
        cleaned = rel_path.strip().lstrip("/")
        if not cleaned or cleaned.startswith(".versions"):
            raise ValueError("Invalid room path")
        target = (self.root / cleaned).resolve()
        if self.root != target and self.root not in target.parents:
            raise ValueError("Path escapes your personal room")
        return target

    def list_files(self) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for p in sorted(self.root.rglob("*")):
            if p.is_file() and ".versions" not in p.relative_to(self.root).parts and not p.name.startswith("._"):  # a Mac puts one beside each file on ExFAT
                st = p.stat()
                out.append({
                    "path": str(p.relative_to(self.root)),
                    "size": st.st_size,
                    "modified": st.st_mtime,
                })
        return out

    def read_file(self, rel_path: str, *, offset: int = 0, part: int = 6000) -> str:
        return self.read_with_status(rel_path, offset=offset, part=part)[0]

    def read_with_status(self, rel_path: str, *, offset: int = 0, part: int = 6000) -> tuple[str, bool]:
        """Keep a document extraction failure distinct from the words inside a file."""
        target = self._safe_path(rel_path)
        if not target.exists() or not target.is_file():
            raise FileNotFoundError(f"No file at '{rel_path}'")
        if target.suffix.lower() in (".pdf", ".docx", ".odt"):
            from ..tools.documents import extract_document_text, wrap_untrusted_document

            # What is long is stored outside of the prompt. With more, a search there would take longer than half a second.
            res = extract_document_text(target, max_chars=500_000)
            if res.get("ok") and res.get("text"):
                meta = f" ({res['pages']} pages)" if res.get("pages") else ""
                trunc = ""
                if res.get("truncated"):
                    of_all = f" of {res['chars']:,}" if res.get("chars") else ""
                    pages = re.findall(r"^--- Page (\d+) ---$", res["text"], re.MULTILINE)
                    of = f" of {res['pages']}" if res.get("pages") else ""
                    end = f", up to page {pages[-1]}{of}. Later ones can be seen with action='view_page'" if pages else ""
                    trunc = f"\n\n...[truncated, only the first {len(res['text']):,}{of_all} characters are kept{end}]"
                header = f"[Extracted {res['kind'].upper()} text from '{rel_path}'{meta} via {res['extractor']}]"
                return f"{header}\n\n{wrap_untrusted_document(target.name, res['text'] + trunc)}", True
            return f"Could not extract text from '{rel_path}': {res.get('note') or 'no readable text found.'}", False
        from ..tools.documents import MAX_DOC_BYTES, wrap_untrusted_document
        from ..tools.web import guess_charset, page_text

        inbox = target.relative_to(self.root).parts[0].casefold() in ("inbox", "cli_tasks")  # Written by others. On a Mac `Inbox/` is the same folder
        size = target.stat().st_size
        if size > self.MAX_FILE_BYTES:
            if size > MAX_DOC_BYTES:
                raise ValueError(f"File '{rel_path}' exceeds {MAX_DOC_BYTES} bytes")
            if type(offset) is not int or not 0 <= offset < size:
                raise ValueError("Invalid byte offset for this file.")
            # Keep each text page bounded without splitting a character.
            with target.open("rb") as stream:
                beginning = stream.read(65_536)
                charset = guess_charset(beginning)
                if b"\x00" in beginning[:4096] and not charset.startswith("utf-16"):
                    raise ValueError("This is not a text file.")
                stream.seek(offset)
                data = stream.read(part)
            decoder = codecs.getincrementaldecoder(charset)(errors="replace")
            chunk = decoder.decode(data, final=offset + len(data) >= size)
            end = offset + len(data) - len(decoder.getstate()[0])
            more = f" Continue with room_file read offset={end}." if end < size else ""
            return f"[Bytes {offset}..{end} of {size}.{more}]\n" + (wrap_untrusted_document(target.name, chunk) if inbox else chunk), True
        if offset:
            raise ValueError("Offset is only available for large text files.")
        data = target.read_bytes()
        if b"\x00" in data[:4096] and not guess_charset(data).startswith("utf-16"):
            raise ValueError("This attachment is not a text file." if inbox else "This is not a text file.")
        text = page_text(data, None).replace("\r\n", "\n").replace("\r", "\n")  # a table of Excel is in the encoding of its Windows, in whatever folder it lies
        return wrap_untrusted_document(target.name, text) if inbox else text, True

    def text_of(self, rel_path: str) -> str | None:
        """What a text file holds that is to be written. None if that is more than can be written at once."""
        from ..tools.web import page_text

        target = self._safe_path(rel_path)
        if not target.is_file():
            return ""
        return page_text(target.read_bytes(), None) if target.stat().st_size <= self.MAX_FILE_BYTES else None

    def write_file(self, rel_path: str, content: str, *, mode: str = "replace") -> str:
        from ..tools.web import guess_charset, page_text

        target = self._safe_path(rel_path)
        if (kind := target.suffix.lower()) in self.NO_TEXT:
            raise ValueError(f"Only plain text can be written here, and no program would open it as a {kind} file. Take .md, .txt, .csv or .html, which Word opens as well. Nothing was written.")
        before, data = target.read_bytes() if target.is_file() else b"", content.encode("utf-8")
        if mode == "append" and before:  # what stands there stays as it is, also in the encoding of his Excel
            charset, there = guess_charset(before), page_text(before, None)
            if b"\x00" in before[:4096] and not charset.startswith("utf-16"):
                raise ValueError(f"'{rel_path}' is not a text file, so nothing was written.")
            content = ("" if there.endswith(("\n", "\r")) else "\n") + content
            if "\r\n" in there:
                content = content.replace("\r\n", "\n").replace("\n", "\r\n")
            try:
                data = before + content.encode(charset)
            except UnicodeEncodeError:  # it has no room for one of these letters
                data = (there + content).encode("utf-8-sig")
        if len(data) > self.MAX_FILE_BYTES:  # a larger one is read only in parts
            raise ValueError(f"'{rel_path}' would have more than {self.MAX_FILE_BYTES:,} bytes, so nothing was written. Go on in a new file.")
        target.parent.mkdir(parents=True, exist_ok=True)
        # Preserve previous version before modifying (honoring "do not harm yourself"), unless all of it stays in the file
        if not data.startswith(before):
            keep_version(self.history_dir, rel_path.replace("/", "__"), before)
        part = target.with_name(f".{uuid.uuid4().hex}.part")  # on a full disk the file stays as it is
        try:
            part.write_bytes(data)
            if target.exists():
                target.open("ab").close()  # one that is write-protected stays so
                shutil.copymode(target, part)
            os.replace(part, target)
        finally:
            part.unlink(missing_ok=True)
        return str(target.relative_to(self.root))
