"""Protect the credentials used by a home, independently of its public settings.

Both settings and OAuth writers already serialize changes to their respective
JSON files. Publish a new immutable encrypted record before the atomic JSON
replacement. A failed replacement leaves the old references usable.
"""

from __future__ import annotations

import copy
import json
import os
import re
import stat
import sys
import tempfile
import uuid
from contextlib import suppress
from pathlib import Path
from typing import Any, Iterator

from cryptography.fernet import Fernet, InvalidToken

_FIELDS = {
    "email_app_password", "telegram_bot_token", "github_token", "federation_token",
    "browser_bridge_token", "computer_use_token", "typesafe_api_key", "groq_api_key",
    "tavily_api_key", "google_tts_api_key", "google_tts_api_key_2", "google_tts_api_key_3",
}
_REF = "$anima_secret_v1"


class StorageError(OSError):
    """Report a storage problem without including a key, a path or a provider response."""


def _sync(directory: Path) -> None:
    if os.name == "nt":
        return
    fd = os.open(directory, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _private_file(path: Path, data: bytes, owner: Path) -> None:
    fd, tmp = tempfile.mkstemp(prefix=".anima-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            if os.name != "nt" and os.geteuid() == 0:
                st = owner.stat()
                os.chown(fd, st.st_uid, st.st_gid)
            stream.write(data)
            stream.flush()
            os.fsync(fd)
        os.replace(tmp, path)
    finally:
        with suppress(OSError):
            os.unlink(tmp)


def _file_key(path: Path) -> bytes:
    if not path.is_absolute():
        raise StorageError("ANIMA_SECRET_KEY_FILE requires an absolute path.")
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    with os.fdopen(fd, "rb") as stream:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or os.name != "nt" and (st.st_mode & 0o077 or st.st_uid != os.geteuid()):
            raise StorageError("Use a private key file owned by the account running Anima (mode 0600).")
        return stream.read(128).strip()


def _platform_key(create: bool) -> bytes:
    # Serialize the first use even across two different homes of this OS user.
    directory = Path.home() / ".config" / "anima"
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (directory / ".key.lock").open("a+b") as lock:
        if os.name == "nt":
            import msvcrt
            lock.seek(0)
            msvcrt.locking(lock.fileno(), msvcrt.LK_LOCK, 1)
        else:
            import fcntl
            fcntl.flock(lock, fcntl.LOCK_EX)
        if sys.platform == "darwin" or os.name == "nt":
            if sys.platform == "darwin":
                from keyring.backends.macOS import Keyring
            else:
                from keyring.backends.Windows import WinVaultKeyring as Keyring
            store = Keyring()
            key = store.get_password("Anima", "vault-v1")
            if key is None and create:
                key = Fernet.generate_key().decode("ascii")
                store.set_password("Anima", "vault-v1", key)
            if not key:
                raise StorageError("The Anima key is missing from the system keychain.")
            return key.encode("ascii")
        path = directory / "vault.key"
        if create and not path.exists():
            _private_file(path, Fernet.generate_key() + b"\n", directory)
            _sync(directory)
        return _file_key(path)


def _cipher(*, create: bool) -> Fernet:
    try:
        key_file = os.environ.get("ANIMA_SECRET_KEY_FILE")
        credentials = os.environ.get("CREDENTIALS_DIRECTORY")
        if key_file:
            key = _file_key(Path(key_file))
        elif credentials and (Path(credentials) / "anima.key").exists():
            key = _file_key(Path(credentials) / "anima.key")
        else:
            key = _platform_key(create)
        return Fernet(key)
    except StorageError:
        raise
    except Exception:
        raise StorageError("Cannot unlock Anima credentials. Check the system keychain or the service key file.") from None


def _entries(path: Path, doc: dict) -> Iterator[tuple[dict, str, str]]:
    if path.name == "agent-account.json":
        if doc.get("key"):
            yield doc, "key", "agent_key"
        return
    fields = ("access_token", "refresh_token", "id_token") if path.name == "chatgpt_auth.json" else _FIELDS
    for name in fields:
        if doc.get(name):
            yield doc, name, name
    if path.name != "config.json":
        return
    keys = doc.get("api_keys")
    if isinstance(keys, dict):
        for name in keys:
            if keys[name]:
                yield keys, name, "api_keys/" + name
    providers = doc.get("providers")
    if isinstance(providers, dict):
        for name, provider in providers.items():
            if isinstance(provider, dict) and provider.get("api_key"):
                yield provider, "api_key", "providers/" + name


def without_credentials(path: Path, data: dict) -> dict:
    """A settings compatibility trial has no need for live credentials or references."""
    clean = copy.deepcopy(data)
    for group, name, _ in _entries(path, clean):
        group[name] = ""
    return clean


def _record(path: Path, ref: str) -> Path:
    if not isinstance(ref, str) or not re.fullmatch("[0-9a-f]{32}", ref):
        raise StorageError("Invalid credential reference.")
    return path.parent / ".credentials" / f"{path.stem}-{ref}.bin"


def unseal(path: Path, data: Any) -> Any:
    """Read legacy values as well as references. Retry a read racing an atomic replacement."""
    for attempt in range(3):
        if not isinstance(data, dict):
            return data
        records: dict[str, dict] = {}
        try:
            for group, name, slot in _entries(path, data):
                item = group[name]
                if not isinstance(item, dict) or _REF not in item:
                    continue
                record = _record(path, item[_REF])
                if record.name not in records:
                    payload = _cipher(create=False).decrypt(record.read_bytes())
                    decoded = json.loads(payload)
                    if decoded["record"] != record.name:
                        raise InvalidToken()
                    records[record.name] = decoded["values"]
                group[name] = records[record.name][slot]
            return data
        except FileNotFoundError:
            if attempt < 2:
                data = json.loads(path.read_text(encoding="utf-8"))
                continue
        except StorageError:
            raise
        except (InvalidToken, KeyError, TypeError, ValueError, OSError):
            pass
        raise StorageError("Could not read the encrypted credentials. Restore the matching key and .credentials directory.")


def _referenced_records(path: Path) -> set[Path] | None:
    # Only retire records referenced BEFORE this write. A directory scan
    # could delete an unpublished record belonging to a concurrent writer.
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(doc, dict):
            return {_record(path, value[_REF]) for fields, key, _ in _entries(path, doc)
                    if isinstance(value := fields[key], dict) and _REF in value}
    except FileNotFoundError:
        return set()
    except (OSError, ValueError):
        pass
    return None


def write_document(path: Path, data: dict) -> None:
    """Called under the owning document's write lock. The JSON is the commit point."""
    previous = _referenced_records(path) or set()
    document = copy.deepcopy(data)
    values = {}
    ref = uuid.uuid4().hex
    for group, name, slot in _entries(path, document):
        values[slot] = group[name]
        group[name] = {_REF: ref}
    raw = (json.dumps(document, indent=2, ensure_ascii=False) + "\n").encode()
    record = _record(path, ref)
    directory = record.parent
    if values:
        if os.name != "nt" and os.geteuid() == 0 and path.parent.stat().st_uid != 0:
            raise StorageError("Save credentials as the owner of the Anima home so the service can unlock them.")
        directory.mkdir(mode=0o700, exist_ok=True)
        if directory.is_symlink():
            raise StorageError("The credential directory must not be a symlink.")
        if os.name != "nt":
            if os.geteuid() == 0:
                owner = path.parent.stat()
                os.chown(directory, owner.st_uid, owner.st_gid)
            directory.chmod(0o700)
        payload = json.dumps({"record": record.name, "values": values}).encode()
        _private_file(record, _cipher(create=True).encrypt(payload), path.parent)
    try:
        if values:
            _sync(directory)
        _private_file(path, raw, path.parent)
    except BaseException:
        # An interrupt can land after the rename has committed. If the
        # document cannot be read, keep the record for recovery.
        current = _referenced_records(path)
        if values and current is not None and record not in current:
            with suppress(OSError):
                record.unlink()
        raise
    # Keep the previous record if the directory update was not durably flushed.
    with suppress(OSError):
        _sync(path.parent)
        if directory.is_dir() and not directory.is_symlink():
            for old in previous:
                old.unlink(missing_ok=True)


def public_url(value: str, *, bridge: bool = False) -> str:
    """Only show plain server addresses. Bridge clients also accept host:port."""
    from urllib.parse import urlsplit
    value = str(value or "").strip()
    if not value or re.search(r"[\s\\?#\x00-\x1f\x7f]", value):
        return ""
    bare = bridge and "://" not in value
    try:
        parts = urlsplit("http://" + value if bare else value)
        if (parts.scheme in ("http", "https") and parts.hostname and parts.username is None
                and parts.port != 0 and not parts.netloc.endswith(":") and (not bare or parts.port)):
            return value
    except ValueError:
        pass
    return ""
