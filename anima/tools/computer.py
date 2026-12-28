"""Computer Use (GUI screen observation & control) with creator-gated timed approval.

Modes (`config.computer_use_mode`):
- "ask" (default on personal Mac): the being can politely ask for GUI access
  (`request_access`), which notifies the creator in Web UI & Telegram; once approved
  for N minutes, she can see the screen (`screenshot`), open apps, click, scroll,
  type Unicode text, and press hotkeys until the timer ends or the creator revokes.
- "always": always granted (ideal for a dedicated Mac mini or desktop VM), until the creator revokes: then it is "ask".
- "off": completely disabled.

Implemented in pure Python stdlib on macOS (screencapture, sips, CoreGraphics via
ctypes, osascript) with Linux xdotool/scrot fallback — zero third-party GUI deps.
"""

from __future__ import annotations

import base64
import contextlib
import ctypes
import logging
import math
import os
import platform
import re
import shutil
import struct
import subprocess
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

from ..credentials import public_url
from ..config import Config
from ..store import Store, utc_now
from .deskdive import DeskDiveMCPClient, NotAgain, RemoteComputerClient, find_deskdive_binary

log = logging.getLogger("anima.computer")

KV_GRANT = "computer_use_grant"
KV_PENDING = "computer_use_pending"
KV_REFUSED = "computer_use_refused:"  # and the resident: what the creator has decided, until she asks again herself

# macOS Quartz CoreGraphics constants for mouse events
_kCGEventMouseMoved = 5
_kCGEventLeftMouseDown = 1
_kCGEventLeftMouseUp = 2
_kCGEventRightMouseDown = 3
_kCGEventRightMouseUp = 4
_kCGMouseButtonLeft = 0
_kCGMouseButtonRight = 1
_kCGHIDEventTap = 0
_kCGScrollEventUnitLine = 1


class _CGPoint(ctypes.Structure):
    _fields_ = [("x", ctypes.c_double), ("y", ctypes.c_double)]


def _mac_quartz():
    cg = ctypes.CDLL("/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics")
    cg.CGEventCreateMouseEvent.argtypes = [ctypes.c_void_p, ctypes.c_uint32, _CGPoint, ctypes.c_uint32]
    cg.CGEventCreateMouseEvent.restype = ctypes.c_void_p
    cg.CGEventSetIntegerValueField.argtypes = [ctypes.c_void_p, ctypes.c_uint32, ctypes.c_int64]
    cg.CGEventPost.argtypes = [ctypes.c_uint32, ctypes.c_void_p]
    cg.CFRelease.argtypes = [ctypes.c_void_p]
    cg.CGEventCreateScrollWheelEvent.argtypes = [ctypes.c_void_p, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_int32]  # what follows is variadic
    cg.CGEventCreateScrollWheelEvent.restype = ctypes.c_void_p
    cg.CGMainDisplayID.restype = ctypes.c_uint32
    for measure in (cg.CGDisplayPixelsWide, cg.CGDisplayPixelsHigh):  # in points, like the mouse
        measure.argtypes, measure.restype = [ctypes.c_uint32], ctypes.c_size_t
    return cg


def _mac_mouse():
    """Quartz for clicks and the wheel. macOS drops those of a program without this permission, and does not say so."""
    cg = _mac_quartz()
    ask = getattr(cg, "CGPreflightPostEventAccess", None)  # since macOS 10.15. It does not prompt
    if ask:
        ask.restype = ctypes.c_bool
        if not ask():
            raise PermissionError("Nothing was done: macOS does not let this program use the mouse. Your creator can allow it in "
                                  "System Settings > Privacy & Security > Accessibility.")
    return cg


def _osascript(script: str, timeout: float = 15.0) -> tuple[bool, str]:
    proc = subprocess.run(["osascript", "-e", script], capture_output=True, text=True, timeout=timeout)
    out = (proc.stdout or proc.stderr or "").strip()
    return proc.returncode == 0, out


def _xdotool(*command: str, timeout: float = 5.0) -> tuple[bool, str]:
    proc = subprocess.run(["xdotool", *command], capture_output=True, text=True, timeout=timeout)
    return proc.returncode == 0, proc.stderr.strip()


class ComputerController:
    """Manages creator permissions and safe GUI actions for Computer Use."""

    def __init__(self, store: Store, config: Config) -> None:
        self.store = store
        self.config = config
        self._deskdive: DeskDiveMCPClient | None = None
        self._points_per_pixel = 1.0  # of the last picture: she clicks on what she has seen there
        self._measured = False  # she may have seen it before a restart
        self._granted_at: str | None = None  # the permission under which the last action was done
        self.tell: Callable[..., Any] = lambda **signal: None  # records a signal for a resident, set by the home

    def active_local_backend(self) -> str:
        self.config.refresh()  # `anima computer backend native` is meant for a running bridge, too, which has no heartbeat that would do this
        pref = str(getattr(self.config, "computer_use_backend", "auto") or "auto").lower()
        if pref == "native":
            return "native"
        if self._deskdive is not None or find_deskdive_binary():
            return "deskdive"
        return "native"

    def close(self) -> None:
        if self._deskdive is not None:
            self._deskdive.close()
            self._deskdive = None

    def _grants(self) -> dict[str, str]:
        """Until when each resident may act. An empty name stands for all of them."""
        grant = self.store.kv_get(KV_GRANT) or {}
        if grant and str(self.config.computer_use_mode or "ask").lower() != "ask":
            self.store.kv_set(KV_GRANT, {})  # he has ended it with the switch, and it must not come back with `ask`
            return {}
        if str(grant.get("granted_at") or "") > (datetime.now(timezone.utc) + timedelta(minutes=1)).isoformat(timespec="seconds"):
            self.store.kv_set(KV_GRANT, {})  # given while the clock ran fast, so it would last as much longer, or begin anew then
            return {}
        valid: dict[str, str] = {}
        for who, until in (grant.get("beings") or {"": grant.get("until")}).items():
            try:
                end = datetime.fromisoformat(until)
            except (TypeError, ValueError):
                continue
            if (end if end.tzinfo else end.replace(tzinfo=timezone.utc)) > datetime.now(timezone.utc):
                valid[who] = until
        return valid

    def _may_act(self, being_id: str) -> bool:
        mode, grants = str(self.config.computer_use_mode or "ask").lower(), self._grants()
        return mode == "always" or mode == "ask" and not {"", being_id}.isdisjoint(grants)

    def _requests(self, *, hours: int = 12) -> list[dict[str, Any]]:
        """What the creator has not decided yet, oldest first and one for each resident. After half a day she can ask again."""
        first = self.store.kv_get(KV_PENDING)
        if not isinstance(first, dict) or not first.get("reason"):
            return []
        since = (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat()
        return [r for r in ({key: value for key, value in first.items() if key != "next"}, *first.get("next", []))
                if str(r.get("requested_at") or "") > since]

    def _save_requests(self, requests: list[dict[str, Any]]) -> None:
        # Earlier builds knew a single request, and find the one that is shown where they look for it.
        self.store.kv_set(KV_PENDING, {**requests[0], "next": requests[1:]} if requests else {})

    def asks(self, being_id: str) -> bool:
        return any(r["being_id"] == being_id for r in self._requests())

    def _take_request(self, shown: dict[str, Any] | None, to: str = "") -> dict[str, Any] | None:
        """End the oldest request, the very one that the creator has read, or that of the resident whom he has named. None if nobody has asked."""
        requests = self._requests()
        if to:
            asked = next((r for r in requests if r["being_id"] == to), None)
        else:
            asked = next((r for r in requests if shown is None or all(r.get(key) == shown.get(key) for key in ("being_id", "reason"))), None)
            if shown is not None and asked is None:
                raise ValueError("This request is no longer waiting. Look at what is asked now.")
        # Those that he has not answered in time are kept for a late yes, see grant_access().
        late = [r for r in self._requests(hours=48) if r not in requests] if asked or to else []
        self._save_requests([*(r for r in requests if r is not asked), *late])
        return asked

    def _answered_by_the_mode(self, mode: str) -> None:
        """In place of `Allow` he can set the mode. Those who wait for his answer would sleep on until their usual hour. And an earlier no is over."""
        with self.store.tx() as c:
            if mode == "always":
                c.execute("DELETE FROM kv WHERE key LIKE ?", (KV_REFUSED + "%",))
                c.execute("DELETE FROM life_signals WHERE dedup_key LIKE 'computer_refused:%' AND consumed_at IS NULL AND episode_id IS NULL")
            for one in self._requests(hours=48):
                self.tell(being_id=one["being_id"], category="approval_decision", severity="urgent" if mode == "always" else "normal",
                          title=f"Creator {'always allows Computer Use now' if mode == 'always' else 'has switched Computer Use off'}",
                          summary=f"Your request: {one['reason']}", dedup_key=f"computer_use:{one['requested_at']}")
            self.store.kv_set(KV_PENDING, {})

    def status(self) -> dict[str, Any]:
        mode = str(self.config.computer_use_mode or "ask").lower()
        if mode in ("always", "off") and self._requests(hours=48) or mode == "always" and self.store.query_one("SELECT 1 FROM kv WHERE key LIKE ? AND value != '\"\"' LIMIT 1", (KV_REFUSED + "%",)):
            self._answered_by_the_mode(mode)
        requests = self._requests() if mode == "ask" else []
        grants = self._grants()
        remote_url = str(getattr(self.config, "computer_use_remote_url", "") or "").strip()
        backend = "remote" if remote_url else self.active_local_backend()
        return {
            "mode": mode,
            "active": mode == "always" or bool(grants),
            "granted_until": max(grants.values(), default=""),
            "granted_to": [] if "" in grants else sorted(grants),
            "grants": grants,  # each of them has an end of its own
            "pending": requests[0] if requests else None,  # the others are shown after it
            "waiting": len(requests),
            "platform": "another computer" if remote_url else platform.system(),
            "backend": backend,
            "deskdive_installed": bool(find_deskdive_binary()),
            "remote_url": public_url(remote_url, bridge=True),
        }

    def request_access(self, being_id: str, reason: str, minutes: int = 30) -> dict[str, Any]:
        mins = max(5, min(240, int(minutes or 30)))
        reason = str(reason or "To help with a task on your desktop.").strip()
        if len(reason) > 400:
            raise ValueError(f"The reason has {len(reason)} characters, and there is room for 400, so nobody was asked. Make it shorter.")
        req = {
            "being_id": being_id,
            "reason": reason,
            "minutes": mins,
            "requested_at": datetime.now(timezone.utc).isoformat(),  # tells it from any other
        }
        with self.store.tx():
            requests = self._requests()
            if same := next((r for r in self._requests(hours=1) if all(r.get(key) == req[key] for key in ("being_id", "reason", "minutes"))), None):
                return same  # small models repeat themselves. A later one renews it and tells him once more
            late = [r for r in self._requests(hours=48) if r not in requests and r["being_id"] != being_id]
            place = next((n for n, r in enumerate(requests) if r["being_id"] == being_id), len(requests))
            self._save_requests([*requests[:place], req, *requests[place + 1:], *late])
            self.store.kv_set(KV_REFUSED + being_id, "")
        self.store.log_event("computer_use_requested", req, being_id=being_id)
        return req

    def grant_access(
        self, minutes: int | str = 30, *, granted_by: str = "creator", shown: dict[str, Any] | None = None, to: str = "",
    ) -> dict[str, Any]:
        """Let the resident who asked use the computer. `shown` is the request that the creator has read, otherwise it is the oldest.
        With `to` he has named the resident himself, and nobody else gets it."""
        mode = str(self.config.computer_use_mode).lower()
        if mode in ("off", "always"):  # "granted for 30 minutes" would be true in neither
            raise ValueError(("Computer Use is switched off, so nobody has got access." if mode == "off" else
                              "Computer Use is always allowed here, also after these minutes.")
                             + " To allow it for a time, first switch it to `ask`, in Settings or with `anima computer mode ask`.")
        # Only an omitted duration gets the default. Never extend a typo to 30 minutes.
        raw = str(minutes).strip()
        if len(raw) > 19 or not raw.isascii() or not raw.isdecimal() or not int(raw):
            raise ValueError("Supply a positive whole number of minutes for Computer Use.")
        mins = min(480, int(raw))
        until = (datetime.now(timezone.utc) + timedelta(minutes=mins)).isoformat(timespec="seconds")
        with self.store.tx() as c:
            earlier = self._requests(hours=48)
            asked = self._take_request(shown, to)
            who = str(asked["being_id"]) if asked else to  # nobody has asked, and he has named nobody: it is for all of them
            grant = {"until": until, "minutes": mins, "granted_by": granted_by, "granted_at": utc_now(), "granted_to": who,
                     "beings": {**self._grants(), who: until}}
            self.store.kv_set(KV_GRANT, grant)
            for one in self.store.query("SELECT id FROM beings WHERE ? IN ('', id)", (who,)):  # his last word counts
                self._has_heard(one["id"])
            for one in [asked] if asked else [r for r in earlier if not to or r["being_id"] == to]:  # she may have gone to sleep since, and the time is running. Or he answers only the next day
                self.tell(being_id=one["being_id"], category="approval_decision", severity="urgent", title=f"Creator granted Computer Use for {mins} minutes",
                          summary=f"You may use the computer until {until[:16]} UTC.\nYour request: {one['reason']}",
                          dedup_key=f"computer_use:{one['requested_at']}")
            if not asked:
                c.execute("DELETE FROM kv WHERE key = ? OR ? = '' AND key LIKE ?", (KV_REFUSED + to, to, KV_REFUSED + "%"))
        self.store.log_event("computer_use_granted", grant)
        return grant

    def deny_access(self, *, shown: dict[str, Any] | None = None, to: str = "") -> dict[str, Any] | None:
        """Turn down one request, as `grant_access` would grant it. Access that somebody has already goes on."""
        with self.store.tx():
            asked = self._take_request(shown, to)
            if asked:
                self.store.kv_set(KV_REFUSED + asked["being_id"], f"has turned down your request (reason: '{asked['reason']}')")
                self.tell(being_id=asked["being_id"], category="approval_decision", severity="normal", title="Creator has turned down your request for Computer Use",
                          summary=f"Your request: {asked['reason']}", dedup_key=f"computer_refused:{asked['requested_at']}")
                self.store.log_event("computer_use_denied", asked)
        return asked

    def _has_heard(self, being_id: str) -> None:
        """Of his no, before the home has told her."""
        with self.store.tx() as c:
            c.execute("DELETE FROM life_signals WHERE being_id = ? AND dedup_key LIKE 'computer_refused:%' AND consumed_at IS NULL AND episode_id IS NULL", (being_id,))

    def revoke_access(self, *, keep_requests: bool = False) -> list[str]:
        """The stop for everybody, also for those who still wait, unless he has their requests in sight.

        Returns who had access. Raises ValueError if they still have it.
        """
        self.config.refresh()
        always = str(self.config.computer_use_mode).lower() == "always"
        if always:  # nobody needs a permission there, so ending those that he has given would stop nobody
            saved = self.config.mutate(lambda cfg: setattr(cfg, "computer_use_mode", "ask"))
            if not saved["ok"]:
                raise ValueError("The stop has failed. Computer Use is always allowed here and goes on, because the change to `ask` could not be "
                                 f"saved: {saved['error']}. If it has to end now, stop the home.")
        with self.store.tx() as c:
            c.execute("DELETE FROM life_signals WHERE dedup_key LIKE 'computer_use:%' AND consumed_at IS NULL AND episode_id IS NULL")  # nobody has told her yet
            had = [""] if always else sorted(self._grants())
            ended = [row["id"] for row in self.store.query("SELECT id FROM beings")] if "" in had else had
            self.store.kv_set(KV_GRANT, {})
            if not keep_requests:
                for one in self._requests():
                    ended.append(one["being_id"])
                    self.tell(being_id=one["being_id"], category="approval_decision", severity="normal", title="Creator has stopped Computer Use for everybody",
                              summary=f"Your request: {one['reason']}", dedup_key=f"computer_refused:{one['requested_at']}")
                self.store.kv_set(KV_PENDING, {})
            for being_id in ended:
                self.store.kv_set(KV_REFUSED + being_id, "has stopped Computer Use for everybody")
            self.store.log_event("computer_use_revoked", {})
        return had

    def _check_allowed(self, being_id: str, action: str, reason: str = "") -> tuple[bool, str]:
        if self.status()["mode"] == "off":
            return False, "Computer Use is disabled (`computer_use_mode = off`)."
        if self._may_act(being_id):
            return True, ""
        req = next((r for r in self._requests() if r["being_id"] == being_id), None)
        if not req and (refused := self.store.kv_get(KV_REFUSED + being_id)):
            self._has_heard(being_id)
            return False, f"Your creator {refused}. Nothing new was asked for. If something has changed, ask again with action='request_access'."
        # Mode is 'ask' and no active grant -> file a polite pending request automatically, unless she has already asked
        req = req or self.request_access(being_id, reason or f"Wants to perform Computer Use action: {action}", minutes=30)
        return False, (
            f"Computer Use requires your creator's temporary approval first. "
            f"A request has been sent to the Web UI and Telegram (reason: '{req['reason']}'). "
            "Wait for approval (they can click Allow or send `/allow_computer 30`) before retrying."
        )

    def execute(self, being_id: str, action: str, args: dict[str, Any]) -> dict[str, Any]:
        act = str(action or "").strip().lower()
        def shown() -> dict[str, Any]:
            """Without what the others have asked for."""
            state = self.status()
            own = next((r for r in self._requests() if r["being_id"] == being_id), None) if state["mode"] == "ask" else None
            # The bridge knows the system there: is it command+c or ctrl+c? It is asked only here, as the page reads the status all the time.
            remote = str(self.config.computer_use_remote_url or "").strip()
            there = RemoteComputerClient(remote, self.config.get_computer_use_token()).health() if remote else {}
            if refused := "" if own or self._may_act(being_id) else self.store.kv_get(KV_REFUSED + being_id):
                self._has_heard(being_id)
            return {**state, **there, "active": self._may_act(being_id), "pending": own, **({"refused": f"Your creator {refused}."} if refused else {})}

        if act == "status":
            return {"ok": True, **shown()}

        if act == "request_access":
            st = self.status()
            if st["mode"] == "off":
                return {"ok": False, "error": "Computer Use is turned off in Settings."}
            if self._may_act(being_id):
                return {"ok": True, "message": "Computer Use is already active.", **shown()}
            req = self.request_access(
                being_id,
                str(args.get("reason") or "Requesting temporary desktop control."),
                int(args.get("minutes") or 30),
            )
            return {
                "ok": True,
                "pending_approval": True,
                "request": req,
                "message": "Sent permission request to your creator (Web UI & Telegram). Wait for their approval before acting.",
            }

        allowed, msg = self._check_allowed(being_id, act, str(args.get("reason") or ""))
        if not allowed:
            return {"ok": False, "needs_approval": True, "error": msg}

        with self.store.tx() as c:
            self.store.log_event("computer_use_action", {"action": act, "args": {k: str(v)[:120] for k, v in args.items()}}, being_id=being_id)
            # She was still awake and has found out herself that she may, so she need not be woken for it.
            c.execute("DELETE FROM life_signals WHERE being_id = ? AND dedup_key LIKE 'computer_%:%' "
                      "AND consumed_at IS NULL AND episode_id IS NULL", (being_id,))

        if act in ("click", "double_click", "right_click", "move") and None in (args.get("x"), args.get("y")):
            return {"ok": False, "error": f"Nothing was done: '{act}' needs both x and y."}
        remote_url = str(getattr(self.config, "computer_use_remote_url", "") or "").strip()
        perform = RemoteComputerClient(remote_url, self.config.get_computer_use_token()).execute_action if remote_url else self.execute_local_action
        granted_at = (self.store.kv_get(KV_GRANT) or {}).get("granted_at")
        # DeskDive pauses at every move of the mouse, also at the one with which he has allowed it. Before its version 0.4.0 this ends such a pause.
        # Since then only he can do that, with Resume on its display, and she reads so with her next action.
        if granted_at != self._granted_at:
            self._granted_at = granted_at
            perform("session_resume", {})
        if act != "type_text" or remote_url:
            return perform(act, args)

        def may_go_on() -> bool:
            self.config.refresh()  # `anima computer revoke` is another process
            return self._may_act(being_id)

        return self.execute_local_action(act, args, may_go_on=may_go_on)

    def execute_local_action(self, action: str, args: dict[str, Any], *, may_go_on: Callable[[], bool] | None = None) -> dict[str, Any]:
        """`may_go_on` is asked now and then while a long text is typed. A bridge does not know it: the permission is in the home that has sent the text."""
        act = str(action or "").strip().lower()
        if isinstance(args.get("keys"), str):
            args = {**args, "keys": [k.strip() for k in args["keys"].replace("+", ",").split(",") if k.strip()]}
        # Prefer DeskDive MCP when configured/installed (with fallback to native OS control as long as nothing was asked of it)
        if self.active_local_backend() == "deskdive":
            try:
                if self._deskdive is None:
                    self._deskdive = DeskDiveMCPClient()
                res = self._deskdive.execute_action(act, args)
                if not res.get("fallback_native"):
                    return res
            except Exception as exc:
                if isinstance(exc, NotAgain) or str(getattr(self.config, "computer_use_backend", "auto")).lower() == "deskdive":
                    return {"ok": False, "backend": "deskdive", "error": f"DeskDive error ({act}): {exc}"}
                log.warning("DeskDive backend error on '%s' (%s); falling back to native OS control.", act, exc)

        sys_name = platform.system()
        try:
            if act == "screenshot":
                return self._screenshot(sys_name)
            if act == "active_window":
                return self._active_window(sys_name)
            if act == "open_app":
                return self._open_app(sys_name, str(args.get("app") or args.get("text") or "").strip())
            if act in ("click", "double_click", "right_click", "move"):
                x = float(args.get("x", 0))
                y = float(args.get("y", 0))
                return self._mouse(sys_name, act, x, y)
            if act == "scroll":
                dx = int(args.get("dx") or 0)
                dy = args.get("dy")
                return self._scroll(sys_name, dx, int(dy) if dy is not None else 0 if dx else -3)
            if act == "type_text":
                return self._type_text(sys_name, str(args.get("text") or ""), may_go_on)
            if act == "hotkey":
                return self._hotkey(sys_name, list(args.get("keys") or []))
            return {"ok": False, "error": f"Unknown computer_use action '{act}'."}
        except Exception as exc:
            return {"ok": False, "error": f"Computer Use error ({act}): {exc}"}

    @staticmethod
    def _longest_side(width: int, height: int) -> int:
        """Of a picture that no model makes smaller before it looks at it, or its clicks would land beside the target. Claude up to 4.6 takes
        1568 pixels on a side, and 1568 squares of 28 pixels in all."""
        longest = max(width, height)
        side = min(1568, longest)
        while math.ceil(math.ceil(width * side / longest) / 28) * math.ceil(math.ceil(height * side / longest) / 28) > 1568:
            side -= 1
        return side

    def _screenshot(self, sys_name: str) -> dict[str, Any]:
        with tempfile.TemporaryDirectory() as td:
            raw_path = Path(td) / "screen.png"
            out_path = Path(td) / "screen.jpg"
            if sys_name == "Darwin":
                res = subprocess.run(["screencapture", "-x", str(raw_path)], capture_output=True, text=True, timeout=15)
                if res.returncode != 0 or not raw_path.exists():
                    return {
                        "ok": False,
                        "error": f"screencapture failed (grant Screen Recording permission in macOS Privacy & Security): {res.stderr.strip()}",
                    }
                cg = _mac_quartz()
                screen = cg.CGMainDisplayID()
                size = struct.unpack(">II", raw_path.read_bytes()[16:24])  # width and height in the head of a PNG
                longest, shown = max(size), self._longest_side(*size)
                subprocess.run(["sips", "-Z", str(shown), "-s", "format", "jpeg", "-s", "formatOptions", "75", str(raw_path), "--out", str(out_path)], capture_output=True, timeout=15)
                img_path = out_path if out_path.exists() else raw_path
                mime = "image/jpeg" if img_path == out_path else "image/png"
                self._points_per_pixel = max(cg.CGDisplayPixelsWide(screen), cg.CGDisplayPixelsHigh(screen)) / (shown if img_path == out_path else longest)
            else:
                tool = shutil.which("scrot") or shutil.which("gnome-screenshot")
                if not tool:
                    return {"ok": False, "error": "No Linux screenshot tool found (install scrot)."}
                cmd = [tool, str(raw_path)] if "scrot" in tool else [tool, "-f", str(raw_path)]
                res = subprocess.run(cmd, capture_output=True, text=True, timeout=15)
                if res.returncode != 0 or not raw_path.exists():
                    return {"ok": False, "error": f"Screenshot failed: {res.stderr.strip()}"}
                img_path = raw_path
                mime = "image/png"
                size = struct.unpack(">II", raw_path.read_bytes()[16:24])
                percent = self._longest_side(*size) * 100 // max(size)
                if percent < 100 and "scrot" in tool:  # it can also write a smaller one, beside another whole one
                    subprocess.run([tool, "-t", str(percent), str(Path(td) / "again.png")], capture_output=True, timeout=15)
                    if (small := Path(td) / "again-thumb.png").exists():
                        img_path = small
                self._points_per_pixel = size[0] / struct.unpack(">I", img_path.read_bytes()[16:20])[0]
            self._measured = True
            b64 = base64.b64encode(img_path.read_bytes()).decode("ascii")
            return {
                "ok": True,
                "message": "Captured current screen screenshot (attached visually to your next turn).",
                "image": {"mime_type": mime, "data_b64": b64},
            }

    def _active_window(self, sys_name: str) -> dict[str, Any]:
        if sys_name == "Darwin":
            ok, out = _osascript(
                'tell application "System Events" to get {name, title of front window} of first application process whose frontmost is true'
            )
            if not ok:
                ok, out = _osascript('tell application "System Events" to get name of first application process whose frontmost is true')
            return {"ok": ok, "window": out}
        if shutil.which("xdotool"):
            r = subprocess.run(["xdotool", "getactivewindow", "getwindowname"], capture_output=True, text=True, timeout=5)
            return {"ok": r.returncode == 0, "window": r.stdout.strip()}
        return {"ok": False, "error": "Unsupported platform for active_window."}

    def _open_app(self, sys_name: str, app: str) -> dict[str, Any]:
        if not app:
            return {"ok": False, "error": "App name or URL is required."}
        if sys_name == "Darwin":
            cmd = ["open", app] if app.startswith(("http://", "https://")) else ["open", "-a", app]
            res = subprocess.run(cmd, capture_output=True, text=True, timeout=15)
            return {"ok": res.returncode == 0, "message": f"Opened '{app}'." if res.returncode == 0 else res.stderr.strip()}
        # xdg-open takes only files and addresses. Firefox is the program firefox.
        program = None if "/" in app else shutil.which(app) or shutil.which(app.lower())
        if not program and not shutil.which("xdg-open"):
            return {"ok": False, "error": "No app launcher available."}
        started = subprocess.Popen([program] if program else ["xdg-open", app], stdin=subprocess.DEVNULL, start_new_session=True)
        try:
            error = started.wait(timeout=3)
        except subprocess.TimeoutExpired:  # it stays open, and on a plain desktop xdg-open does so as long as the browser
            error = 0
        if error:
            why = f"{program} has ended" if program else f"there is no program '{app}' here, and xdg-open has ended"
            return {"ok": False, "error": f"Nothing was opened: {why} with error {error}."}
        return {"ok": True, "message": f"Opened '{app}'."}

    def _mouse(self, sys_name: str, act: str, x: float, y: float) -> dict[str, Any]:
        if not self._measured:
            with contextlib.suppress(Exception):  # it is only for the size, and she may know the place without a picture
                self._screenshot(sys_name)
        if sys_name == "Darwin":
            cg = _mac_mouse()
            pt = _CGPoint(x * self._points_per_pixel, y * self._points_per_pixel)
            if act == "move":
                ev = cg.CGEventCreateMouseEvent(None, _kCGEventMouseMoved, pt, _kCGMouseButtonLeft)
                cg.CGEventPost(_kCGHIDEventTap, ev)
                cg.CFRelease(ev)
                return {"ok": True, "message": f"Moved cursor to ({x:.0f}, {y:.0f})."}
            down_type = _kCGEventRightMouseDown if act == "right_click" else _kCGEventLeftMouseDown
            up_type = _kCGEventRightMouseUp if act == "right_click" else _kCGEventLeftMouseUp
            btn = _kCGMouseButtonRight if act == "right_click" else _kCGMouseButtonLeft
            clicks = 2 if act == "double_click" else 1
            for count in range(1, clicks + 1):
                e_down = cg.CGEventCreateMouseEvent(None, down_type, pt, btn)
                e_up = cg.CGEventCreateMouseEvent(None, up_type, pt, btn)
                cg.CGEventSetIntegerValueField(e_down, 1, count)
                cg.CGEventSetIntegerValueField(e_up, 1, count)
                cg.CGEventPost(_kCGHIDEventTap, e_down)
                cg.CGEventPost(_kCGHIDEventTap, e_up)
                cg.CFRelease(e_down)
                cg.CFRelease(e_up)
            return {"ok": True, "message": f"Performed {act} at ({x:.0f}, {y:.0f})."}
        if shutil.which("xdotool"):
            ok, out = _xdotool("mousemove", *(str(int(at * self._points_per_pixel)) for at in (x, y)))
            if ok and act != "move":
                ok, out = _xdotool("click", *{"click": ["1"], "double_click": ["--repeat", "2", "1"], "right_click": ["3"]}[act])
            return {"ok": ok, "message": f"Performed {act} at ({x:.0f}, {y:.0f})." if ok else out}
        return {"ok": False, "error": "xdotool not installed on Linux."}

    def _scroll(self, sys_name: str, dx: int, dy: int) -> dict[str, Any]:
        if sys_name == "Darwin":
            cg = _mac_mouse()
            ev = cg.CGEventCreateScrollWheelEvent(None, _kCGScrollEventUnitLine, 2, int(dy), ctypes.c_int32(int(dx)))
            cg.CGEventPost(_kCGHIDEventTap, ev)
            cg.CFRelease(ev)
            return {"ok": True, "message": f"Scrolled (dx={dx}, dy={dy})."}
        if shutil.which("xdotool"):
            ok, out = True, ""
            for lines, button in ((dy, "4" if dy > 0 else "5"), (dx, "6" if dx > 0 else "7")):  # up or down, left or right, with the signs of the Mac
                if lines and ok:
                    ok, out = _xdotool("click", "--repeat", str(abs(lines)), "--delay", "12", button, timeout=5 + abs(lines) / 20)
            return {"ok": ok, "message": f"Scrolled (dx={dx}, dy={dy})." if ok else out}
        return {"ok": False, "error": "xdotool not installed."}

    def _type_text(self, sys_name: str, text: str, may_go_on: Callable[[], bool] | None = None) -> dict[str, Any]:
        if not text:
            return {"ok": False, "error": "Text cannot be empty."}
        if sys_name == "Darwin":
            # Use pbcopy + Cmd+V so full Ukrainian / Unicode text types reliably regardless of keyboard layout. As a service the home has no
            # locale, and both programs would take the text for another encoding.
            as_text: dict[str, Any] = {"timeout": 5, "env": {**os.environ, "LC_ALL": "en_US.UTF-8"}}
            before = subprocess.run(["pbpaste"], capture_output=True, **as_text).stdout
            subprocess.run(["pbcopy"], input=text.encode("utf-8"), check=True, **as_text)
            ok, out = _osascript('tell application "System Events" to keystroke "v" using {command down}')
            time.sleep(0.5)  # the program fetches it only now
            subprocess.run(["pbcopy"], input=before, **as_text)  # what he has copied. A picture is lost, and then her text must not stay there either
            return {"ok": ok, "message": f"Typed {len(text)} characters." if ok else out}
        if shutil.which("xdotool"):
            size = 50 if may_go_on else len(text)  # it waits 12 ms after each character, and the creator can end her access meanwhile
            for at in range(0, len(text), size):
                if at and not may_go_on():
                    ok, out = False, "your access has ended meanwhile."
                else:
                    ok, out = _xdotool("type", "--clearmodifiers", "--", text[at:at + size], timeout=10 + size / 20)
                if not ok:
                    return {"ok": False, "error": f"Only the first {at:,} of {len(text):,} characters were typed: {out}" if at else out}
            return {"ok": True, "message": f"Typed {len(text)} characters."}
        return {"ok": False, "error": "xdotool not installed."}

    def _hotkey(self, sys_name: str, keys: list[str]) -> dict[str, Any]:
        if not keys:
            return {"ok": False, "error": "Provide keys list, e.g. ['command', 'c'] or ['return']."}
        if sys_name == "Darwin":
            mod_map = {"cmd": "command down", "command": "command down", "ctrl": "control down", "control": "control down",
                       "alt": "option down", "option": "option down", "shift": "shift down"}
            code_map = {"return": 36, "enter": 36, "tab": 48, "space": 49, "escape": 53, "esc": 53, "backspace": 51,
                        "delete": 51, "up": 126, "down": 125, "left": 123, "right": 124, "home": 115, "end": 119, "pageup": 116, "pagedown": 121,
                        "forwarddelete": 117, "f1": 122, "f2": 120, "f3": 99, "f4": 118, "f5": 96, "f6": 97, "f7": 98, "f8": 100, "f9": 101,
                        "f10": 109, "f11": 103, "f12": 111}
        else:  # the names of X. command+c is ctrl+c there
            mod_map = {"cmd": "ctrl", "command": "ctrl", "ctrl": "ctrl", "control": "ctrl", "alt": "alt", "option": "alt", "shift": "shift",
                       "super": "super", "meta": "super"}
            names = ["Return", "Tab", "space", "Escape", "BackSpace", "Delete", "Up", "Down", "Left", "Right", "Home", "End", "Page_Up", "Page_Down",
                     "Insert", "Print", "Menu", "super", *(f"F{n}" for n in range(1, 13))]
            code_map = {"enter": "Return", "esc": "Escape", "forwarddelete": "Delete", **{name.replace("_", "").lower(): name for name in names}}
        *held, main_key = [k.lower() if len(k) == 1 else re.sub(r"[\s_-]", "", k.lower()) for k in keys]
        if unknown := [k for k in held if k not in mod_map]:
            return {"ok": False, "error": f"Nothing was pressed: '{unknown[0]}' cannot be held. Known are {', '.join(mod_map)}."}
        if len(main_key) != 1 and main_key not in code_map:  # `keystroke` would write the name into the document, and xdotool press only the rest
            return {"ok": False, "error": f"Nothing was pressed: there is no key '{main_key}'. Known are single characters and {', '.join(code_map)}."}
        mods = [mod_map[k] for k in held]
        if sys_name == "Darwin":
            using = f" using {{{', '.join(mods)}}}" if mods else ""
            if main_key in code_map:
                script = f'tell application "System Events" to key code {code_map[main_key]}{using}'
            else:
                safe = main_key.replace("\\", "\\\\").replace('"', '\\"')
                script = f'tell application "System Events" to keystroke "{safe}"{using}'
            ok, out = _osascript(script)
            return {"ok": ok, "message": f"Pressed {'+'.join(keys)}." if ok else out}
        if shutil.which("xdotool"):
            key = code_map.get(main_key, main_key)
            by_name = main_key in code_map or re.fullmatch("[a-z0-9]", key)  # a comma is `comma` there, but the number of any sign does as well
            ok, out = _xdotool("key", "+".join([*mods, key if by_name else f"U{ord(key):04X}"]))
            return {"ok": ok, "message": f"Pressed {'+'.join([*mods, key])}." if ok else out}
        return {"ok": False, "error": "xdotool not installed."}
