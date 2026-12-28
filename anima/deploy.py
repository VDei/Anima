"""24/7 background service installer for macOS (LaunchAgent) and Linux (systemd)."""

from __future__ import annotations

import os
import platform
import plistlib
import re
import subprocess
import sys
from pathlib import Path
from typing import Any, Callable
from xml.sax.saxutils import escape

from .config import Config, usual_home_dir

MAC_LABEL = "com.anima.home"
LINUX_UNIT = "anima.service"


def _anima_executable() -> Path:
    venv_bin = Path(sys.executable).parent / "anima"
    if venv_bin.exists():
        return venv_bin
    return Path(sys.executable)


def _repo_dir() -> Path:
    return Path(__file__).resolve().parent.parent


def _call(*command: str) -> None:
    done = subprocess.run(command, capture_output=True, text=True)
    if done.returncode:
        raise RuntimeError(f"`{' '.join(command)}` failed: {(done.stderr or done.stdout).strip() or done.returncode}")


def _unit_word(text: str) -> str:
    """One word of a systemd command or variable, also if it holds spaces."""
    return '"' + str(text).replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%") + '"'


def _home_of(service: Path) -> str:
    """The home that a service file is for. If it names none, like the one that the guide shows, it is the usual one."""
    if not service.exists():
        return ""
    if service.suffix != ".plist":
        unit = service.read_text(encoding="utf-8", errors="replace")
        named = re.search(r'\bANIMA_HOME=((?:[^"\\\n]|\\.)*)', unit)
        command = os.path.expandvars(unit.replace("\\\n", " ").replace("$$", "\0")).replace("\0", "$")  # $$ stands for a plain $
        option = re.search(r"""^ExecStart=.*\s["']?--home["']?[\s=]\s*(?:"((?:[^"\\\n]|\\.)*)|'([^'\n]*)|([^\s"']+))""", command, re.M)
        if option and not (named and named[1].startswith(option[option.lastindex] + " ")):  # it wins. Earlier builds have written a path with blanks without quotes
            named = option
        said = re.sub(r"\\(.)|%([%h])", lambda m: m[1] or {"%": "%", "h": str(Path.home())}[m[2]], named[named.lastindex]).strip() if named else ""
        return said or str(usual_home_dir())
    try:
        job = plistlib.loads(service.read_bytes())
        words = job.get("ProgramArguments") or []
        option = next((word[7:] or after for word, after in zip(words, [*words[1:], ""]) if word.partition("=")[0] == "--home"), "")
        return str(option or job.get("EnvironmentVariables", {}).get("ANIMA_HOME") or usual_home_dir())
    except Exception:  # damaged
        return ""


_OURS = ("ANIMA_HOME", "HF_HUB_DISABLE_XET", "PATH")  # the variables that the file itself sets


def _his_variables(service: Path) -> dict[str, str]:
    """What he has added to the environment in the earlier service file, for example HTTPS_PROXY: each name with its line for the new one."""
    if not service.exists():
        return {}
    if service.suffix == ".plist":
        try:
            named = plistlib.loads(service.read_bytes()).get("EnvironmentVariables") or {}
            return {name: f"    <key>{escape(name)}</key><string>{escape(str(value))}</string>\n" for name, value in named.items() if name not in _OURS}
        except Exception:
            return {"nothing, because it is damaged": ""}
    kept: dict[str, str] = {}
    unit = re.sub(r"(?m)^[ \t]*[#;].*\n", "", service.read_text(encoding="utf-8", errors="replace"))
    for setting, said in re.findall(r"(?m)^[ \t]*((?:Pass|Unset)?Environment|EnvironmentFile|LoadCredential(?:Encrypted)?)[ \t]*=((?:[^\\\n]|\\[\s\S])*)", unit):
        said = said.replace("\\\n", " ").strip()  # a line can go on in the next one
        if setting.startswith("LoadCredential"):
            if said.lstrip("\"'").startswith("anima.key:"):
                kept["anima.key"] = f"{setting}={said}\n"
            continue
        if setting != "Environment":
            kept[f"{setting}={said}"] = f"{setting}={said}\n"
            continue
        # One line can set several variables. Each stays as it is written: the quotes, `%` and the backslashes mean something to systemd.
        for word in re.findall(r"""(?:[^ \t"'\\]|\\.|"(?:[^"\\]|\\.)*"|'(?:[^'\\]|\\.)*'|["'\\].*)+""", said):
            if (name := re.match(r"""["']?([A-Za-z_]\w*)["']?=""", word)) and name[1] not in _OURS:
                kept[name[1]] = f"Environment={word}\n"
    return kept


def _keep_the_other(service: Path, home: Path) -> None:
    """There is one service, so that of a second home would silently take the place of the first."""
    if (other := _home_of(service)) and Path(other).expanduser().resolve() != home.resolve():
        raise RuntimeError(f"There is a service for another home already, {other}: {service}. `anima service uninstall` removes it.")


def install_service(config: Config, *, mode: str = "ui", dry_run: bool = False, begin: Callable[[], Any] = lambda: None) -> dict[str, Any]:
    """Writes the file and starts the service. `begin` makes the home, if it is to be this one."""
    sys_name = platform.system()
    exe = _anima_executable()
    repo = _repo_dir()
    args = [str(exe)]
    if exe.name != "anima":
        args.extend(["-m", "anima"])
    args.extend(["--home", str(config.home)])
    if mode == "ui":
        args.extend(["ui", "--no-browser", "--existing"])
    else:
        args.extend(["run", "--existing"])

    # Programs such as npx for MCP servers are found as in the terminal that installs the service.
    path = os.environ.get("PATH") or os.defpath
    key_path = os.environ.get("ANIMA_SECRET_KEY_FILE", "")
    if key_path and (not Path(key_path).is_absolute() or any(ch in key_path for ch in "\r\n")):
        raise RuntimeError("ANIMA_SECRET_KEY_FILE requires an absolute, single-line path.")
    if sys_name == "Darwin":
        plist_dir = Path.home() / "Library" / "LaunchAgents"
        plist_path = plist_dir / f"{MAC_LABEL}.plist"
        kept = _his_variables(plist_path)
        key_line = ""
        if key_path and "ANIMA_SECRET_KEY_FILE" not in kept and not dry_run:
            key_line = f"    <key>ANIMA_SECRET_KEY_FILE</key><string>{escape(key_path)}</string>\n"
        arg_xml = "\n    ".join(f"<string>{escape(a)}</string>" for a in args)
        log_out = escape(str(config.home / "service.log"))
        content = (
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            '<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">\n'
            '<plist version="1.0">\n<dict>\n'
            f'  <key>Label</key><string>{MAC_LABEL}</string>\n'
            f'  <key>ProgramArguments</key>\n  <array>\n    {arg_xml}\n  </array>\n'
            f'  <key>WorkingDirectory</key><string>{escape(str(repo))}</string>\n'
            f'  <key>EnvironmentVariables</key>\n  <dict>\n'
            f'    <key>ANIMA_HOME</key><string>{escape(str(config.home))}</string>\n'
            f'    <key>HF_HUB_DISABLE_XET</key><string>1</string>\n'
            f'    <key>PATH</key><string>{escape(path)}</string>\n'
            + key_line + "".join(kept.values() if not dry_run else ()) +  # a dry run is for the eyes, and some of them are secrets
            f'  </dict>\n'
            f'  <key>StandardOutPath</key><string>{log_out}</string>\n'
            f'  <key>StandardErrorPath</key><string>{log_out}</string>\n'
            '  <key>RunAtLoad</key><true/>\n'
            '  <key>KeepAlive</key><true/>\n'
            '</dict>\n</plist>\n'
        )
        if not dry_run:
            _keep_the_other(plist_path, config.home)
            begin()
            plist_dir.mkdir(parents=True, exist_ok=True)
            plist_path.write_text(content, encoding="utf-8")
            subprocess.run(["launchctl", "unload", str(plist_path)], capture_output=True)
            _call("launchctl", "load", "-w", str(plist_path))
            _call("launchctl", "list", MAC_LABEL)  # `load` may report an error and still exit with 0
        return {"ok": True, "platform": "macOS", "path": str(plist_path), "content": content, "loaded": not dry_run, "kept": list(kept)}

    # Linux user systemd service (~/.config/systemd/user/anima.service)
    unit_dir = Path.home() / ".config" / "systemd" / "user"
    unit_path = unit_dir / LINUX_UNIT
    kept = _his_variables(unit_path)
    key_line = ""
    if key_path and "anima.key" not in kept and "ANIMA_SECRET_KEY_FILE" not in kept and not dry_run:
        key_line = f"Environment={_unit_word('ANIMA_SECRET_KEY_FILE=' + key_path)}\n"
    exec_line = " ".join(_unit_word(arg).replace("$", "$$") for arg in args)
    content = (
        "[Unit]\n"
        "Description=Anima Autonomous Home\n"
        "After=network-online.target\n\n"
        "[Service]\n"
        "Type=simple\n"
        f"WorkingDirectory={str(repo).replace('%', '%%')}\n"
        f"Environment={_unit_word(f'ANIMA_HOME={config.home}')}\n"
        "Environment=HF_HUB_DISABLE_XET=1\n"
        f"Environment={_unit_word(f'PATH={path}')}\n"
        + key_line + "".join(kept.values() if not dry_run else ()) +
        f"ExecStart={exec_line}\n"
        "Restart=always\n"
        "RestartSec=5\n\n"
        "[Install]\n"
        "WantedBy=default.target\n"
    )
    if not dry_run:
        _keep_the_other(unit_path, config.home)
        begin()
        unit_dir.mkdir(parents=True, exist_ok=True)
        unit_path.write_text(content, encoding="utf-8")
        _call("systemctl", "--user", "daemon-reload")
        _call("systemctl", "--user", "enable", LINUX_UNIT)
        _call("systemctl", "--user", "restart", LINUX_UNIT)  # `enable --now` leaves a running one with the old file
    return {"ok": True, "platform": "Linux", "path": str(unit_path), "content": content, "loaded": not dry_run, "kept": list(kept)}


def uninstall_service() -> dict[str, Any]:
    if platform.system() == "Darwin":
        plist_path = Path.home() / "Library" / "LaunchAgents" / f"{MAC_LABEL}.plist"
        if plist_path.exists():
            subprocess.run(["launchctl", "unload", "-w", str(plist_path)], capture_output=True)  # it exits with 0 also if it has failed
            if subprocess.run(["launchctl", "list", MAC_LABEL], capture_output=True).returncode == 0:
                raise RuntimeError(f"`launchctl unload -w {plist_path}` has not stopped it.")
            plist_path.unlink(missing_ok=True)
            return {"ok": True, "removed": str(plist_path)}
        return {"ok": True, "removed": None}
    unit_path = Path.home() / ".config" / "systemd" / "user" / LINUX_UNIT
    if unit_path.exists():
        _call("systemctl", "--user", "disable", "--now", LINUX_UNIT)
        unit_path.unlink(missing_ok=True)
        subprocess.run(["systemctl", "--user", "daemon-reload"], capture_output=True)
        return {"ok": True, "removed": str(unit_path)}
    return {"ok": True, "removed": None}


def service_status() -> dict[str, Any]:
    if platform.system() == "Darwin":
        plist_path = Path.home() / "Library" / "LaunchAgents" / f"{MAC_LABEL}.plist"
        res = subprocess.run(["launchctl", "list", MAC_LABEL], capture_output=True, text=True)
        running = '"PID" = ' in res.stdout  # it also lists one that ends again and again
        return {"platform": "macOS", "installed": plist_path.exists(), "running": running, "path": str(plist_path), "home": _home_of(plist_path)}
    unit_path = Path.home() / ".config" / "systemd" / "user" / LINUX_UNIT
    res = subprocess.run(["systemctl", "--user", "is-active", LINUX_UNIT], capture_output=True, text=True)
    if not (state := res.stdout.strip()):  # for example without a login session
        raise RuntimeError(f"`systemctl --user is-active {LINUX_UNIT}` failed: {res.stderr.strip() or res.returncode}")
    return {"platform": "Linux", "installed": unit_path.exists(), "running": state == "active", "path": str(unit_path), "home": _home_of(unit_path)}
