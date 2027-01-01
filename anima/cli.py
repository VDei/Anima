"""Command-line interface for Anima."""

from __future__ import annotations

import argparse
import builtins
import errno
import http.client
import json
import logging
import os
import re
import sqlite3
import sys
import textwrap
import time
from pathlib import Path
from typing import Any, Sequence

from .channels.telegram import TelegramBridge, wrong_setting
from .config import ZONES, Config, _read_dotenv
from .core.being import BeingRoom
from .core.charter import _wake_time
from .core.world import HomeInUse, World
from .providers.base import ProviderError, parse_model_spec
from .store import age_of_copy, automatic_copies, damage_in
from .timezones import find_zone
from .tools.web import plain_http_refusal
from .web.server import run_ui


def _harmless(text: str) -> str:
    return re.sub(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]", " ", text)


def print(*words: Any, **options: Any) -> None:
    """Strangers have written some of what the commands show. A control character in it can command the terminal, for example hide what stands beside it."""
    builtins.print(*(_harmless(str(word)) for word in words), **options)


class _HarmlessLog(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        return _harmless(super().format(record))


def _copies(cfg: Config) -> list[Path]:
    """The daily copies of the database, the newest first. Earlier builds have left empty ones."""
    return sorted((copy for copy in automatic_copies(cfg.backups_dir) if copy.stat().st_size), key=age_of_copy, reverse=True)


def _is_lost(cfg: Config) -> bool:
    """Only the copies of the database are left. A World would begin a new life, whose copies push them out one after the other."""
    return bool(_copies(cfg)) and not (cfg.db_path.exists() and cfg.db_path.stat().st_size)


def _need_home(cfg: Config, existing: bool | None = None) -> None:
    """With `existing` it must be there: what stops her must not be confirmed for another one. Otherwise its settings are enough. An empty folder can be
    the place of a disk that is missing: a service waits for it, and would go on with a home that any command had begun there."""
    if (existing or existing is None and not cfg.config_path.exists()) and not cfg.db_path.exists() and not _is_lost(cfg):
        raise SystemExit(f"There is no home in {cfg.home}. Name the right one with --home or ANIMA_HOME. If it lies on a disk of its own, this disk may be "
                         "missing now. `anima init` begins a new home.")


def _check_database(cfg: Config, existing: bool | None = None) -> None:
    _need_home(cfg, existing)
    if _is_lost(cfg):
        raise SystemExit(f"The database {cfg.db_path} is missing or empty, but there are daily copies of it. `anima doctor` says how to go "
                         f"back to one. To begin a new life in this home, move the folder {cfg.backups_dir} away first.")


def _world(args: argparse.Namespace, *, existing: bool | None = None) -> World:
    cfg = Config.load(args.home)
    _check_database(cfg, existing)
    return World(cfg)


def _resident_id(w: World, ref: str) -> str:
    being = w.get_being(ref)
    if not being:
        raise ValueError("Unknown or ambiguous resident. Use the resident ID.")
    return being["id"]


def cmd_init(args: argparse.Namespace) -> int:
    w = _world(args, existing=False)
    try:
        if args.model and (problem := w.router.problem_with(args.model)):
            raise ValueError(problem)
        being = w.ensure_initialized(primary_name=args.name or "Anima", model=args.model)
        print(f"Anima home ready at: {w.config.home}")
        print(f"Primary being: {being['name']} ({being['id']}) on model `{being['model']}`")
        if args.name and " ".join(args.name.split()) != being["name"] or args.model and args.model != being["model"]:  # another command can have made it just now
            print("This home was there already, so --name and --model have changed nothing. `anima model SPEC` chooses another model.", file=sys.stderr)
            return 1
        if args.wake:
            print("Running first waking...")
            res = w.wake_being(being["id"], "manual")
            if res.get("skipped"):
                print(f"First waking skipped ({res['skipped']}).")
                return 0 if res["skipped"] == "already_awake" else 1
            if res.get("ok"):
                print(f"First waking complete ({res['steps']} steps). Summary: {res['summary']}")
                msgs = w.conversation(being["id"], limit=5)
                for m in msgs:
                    if m["sender_type"] == "being":
                        print(f"\n[{being['name']}]:\n{m['content']}\n")
            else:
                print(f"Waking failed: {res.get('error')}", file=sys.stderr)
                return 1
        return 0
    finally:
        w.close()


def cmd_ui(args: argparse.Namespace) -> int:
    w = _world(args, existing=getattr(args, "existing", False))
    run_ui(w, host=args.host, port=args.port, open_browser=not args.no_browser)
    return 0


def cmd_run(args: argparse.Namespace) -> int:
    w = _world(args, existing=getattr(args, "existing", False))
    w.ensure_initialized()
    tg = TelegramBridge(w)
    try:
        w.start_daemon()
        if tg.enabled:
            tg.start()
            print("Telegram bridge active.")
        print(f"Anima home running headless at {w.config.home}. Ctrl+C to stop.")
        while True:
            tg.start()  # no-op while it runs; without a token it waits for `anima telegram --token`
            w.pulse(wait=False)
            time.sleep(3.0)
    except HomeInUse as exc:
        print(exc, file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("\nStopping Anima safely...")
    finally:
        tg.stop()
        w.close()
    return 0


def cmd_say(args: argparse.Namespace) -> int:
    w = _world(args)
    try:
        w.ensure_initialized()
        text = " ".join(args.message).strip()
        if not text:
            text = sys.stdin.read().strip()
        if not text:
            print("Nothing to send.", file=sys.stderr)
            return 1
        target = w.get_being(args.to)
        if not target:
            print("Unknown or ambiguous recipient. Use an exact ID.", file=sys.stderr)
            return 1
        bid = target["id"]
        before_ids = {m["id"] for m in w.conversation(bid, limit=100)}
        res = w.handle_creator_input(text, being_id=bid, channel="cli", wake_async=False)
        if res.get("task_receipt"):
            print(res["task_receipt"]["ack"])
        if res.get("reply"):
            print(res["reply"])
            return 0 if res.get("ok") else 1
        if not res.get("ok"):
            print(f"Error: {res.get('error')}", file=sys.stderr)
            return 1
        ep = res.get("episode") or {}
        if ep and not ep.get("ok"):
            print(f"Model error: {ep.get('error')}", file=sys.stderr)
            return 1
        after = w.conversation(bid, limit=100)
        new_replies = [m for m in after if m["id"] not in before_ids and m["sender_type"] == "being"]
        if new_replies:
            for m in new_replies:
                print(m["content"])
                for file in m["attachments"]:
                    print(f"[File: {BeingRoom(w.config.rooms_dir, bid).root / str(file.get('room_path') or file.get('filename') or '')}]")
        elif res.get("paused"):
            print("Letter stored. The home is paused, so she will read it after `anima resume`.")
        elif ep.get("skipped"):
            print("Letter stored. She is awake at the moment and reads it before she goes to sleep.")
        else:
            print("(No letter sent.)")
        return 0
    finally:
        w.close()


def cmd_model(args: argparse.Namespace) -> int:
    w = _world(args, existing=False if args.spec else None)
    try:
        w.ensure_initialized()
        if not args.spec:
            for b in w.list_beings():
                print(
                    f"{b['name']} ({b['id']}):\n"
                    f"  primary:    {b['model']}\n"
                    f"  background: {b.get('background_model') or '(same as primary)'}\n"
                    f"  fallback:   {b.get('fallback_model') or '(none)'}"
                )
            return 0
        res = w.set_model(args.spec, being_id=None if args.all else _resident_id(w, args.being), role=args.role)
        label = res["model"] or "(cleared)"
        print(f"Set {res['role']} model to `{label}` for: {', '.join(res['updated_beings'])}")
        if res["problem"]:
            print(res["problem"], file=sys.stderr)
        return 0
    finally:
        w.close()


def cmd_models(args: argparse.Namespace) -> int:
    from .providers.router import ModelRouter

    cfg = Config.load(args.home)
    router = ModelRouter(cfg)
    cat = router.catalog()
    print(f"Default model: {cat['default_model']}\n")
    print("Local models detected:")
    if not cat["local"] and not cat.get("auth_required"):
        print("  (none running — start Unsloth Studio, Ollama, LM Studio, or llama.cpp)")
    for item in cat.get("auth_required") or []:
        print(f"  ! {item['hint']}")
    for m in cat["local"]:
        extra = []
        if m.get("loaded") is True:
            extra.append("loaded")
        if m.get("context_length"):
            extra.append(f"{m['context_length']} ctx")
        suffix = f" ({', '.join(extra)})" if extra else ""
        print(f"  - {m['spec']}{suffix}  [{m['base_url']}]")
    print("\nCloud providers:")
    for c in cat["cloud"]:
        st = "key configured" if c["configured"] else "no API key"
        print(f"  - {c['provider']} ({st}): {', '.join(c['examples'])}")
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    w = _world(args)
    try:
        w.ensure_initialized()
        print(f"Home: {w.config.home} | Running: {'yes' if w.runs_elsewhere() else 'no (a build from before December 2026 does not show it)'}"
              f" | Paused: {w.is_paused()} | UI lang: {w.config.ui_language}")
        for b in w.list_beings():
            st = b["state"]
            print(
                f"  • {b['name']} ({b['id']}, {b['kind']}) — {b['status']} | "
                f"model: {b['model']} | mood: {st.get('mood', '-')} | next wake: {b.get('next_wake_at') or '-'}"
            )
        return 0
    finally:
        w.close()


def cmd_wake(args: argparse.Namespace) -> int:
    w = _world(args)
    try:
        w.ensure_initialized()
        res = w.wake_being(_resident_id(w, args.being), "manual")
        print(json.dumps(res, indent=2, ensure_ascii=False))
        return 0 if res.get("ok") else 1
    finally:
        w.close()


def cmd_dream(args: argparse.Namespace) -> int:
    w = _world(args)
    try:
        w.ensure_initialized()
        res = w.dream_being(_resident_id(w, args.being))
        print(json.dumps(res, indent=2, ensure_ascii=False))
        return 0
    except ProviderError as exc:
        print(f"Dream failed: {exc}", file=sys.stderr)
        return 1
    finally:
        w.close()


def cmd_lint(args: argparse.Namespace) -> int:
    from .memory.lint import format_lint_report, lint_memory_graph

    w = _world(args)
    try:
        b = w.get_being(args.being)
        if not b:
            print(f"Being not found: {args.being}", file=sys.stderr)
            return 1
        report = lint_memory_graph(w.store, b["id"])
        if args.json:
            print(json.dumps(report, indent=2, ensure_ascii=False))
        else:
            print(format_lint_report(report, compact=False))
        return 0
    finally:
        w.close()


def cmd_journal(args: argparse.Namespace) -> int:
    w = _world(args)
    try:
        episodes = w.store.query(
            "SELECT id, trigger, status, started_at, model, steps, summary, mood FROM episodes WHERE being_id = ? ORDER BY id DESC LIMIT ?",
            (_resident_id(w, args.being), args.limit),
        )
        for ep in episodes:
            print(f"#{ep['id']} [{ep['trigger']}] {ep['status']} ({_wake_time(ep['started_at'], w.config.get_timezone())}, {ep['steps']} steps, {ep['model']})")
            if ep.get("summary"):
                print(f"  Summary: {ep['summary']}")
            if ep.get("mood"):
                print(f"  Mood: {ep['mood']}")
        return 0
    finally:
        w.close()


def cmd_export_lora(args: argparse.Namespace) -> int:
    w = _world(args)
    try:
        res = w.export_lora(args.being)
        print(f"Exported {res['total_samples']} samples for {res['being_name']}")
        print(f"  Train: {res['train_path']}")
        print(f"  Valid: {res['valid_path']}")
        return 0
    finally:
        w.close()


def cmd_train_lora(args: argparse.Namespace) -> int:
    w = _world(args)
    try:
        res = w.train_lora(args.being, base_model=args.base_model or "", iters=args.iters)
        if not res.get("ok"):
            print(f"LoRA training did not run: {res.get('error')}", file=sys.stderr)
            return 1
        print(f"LoRA adapter trained ({res.get('samples')} samples, {max(10, args.iters)} iters)")
        print(f"  Adapter path: {res.get('adapter_path')}")
        return 0
    finally:
        w.close()


def cmd_service(args: argparse.Namespace) -> int:
    from .deploy import install_service, service_status, uninstall_service

    cfg = Config.load(args.home)
    if args.action == "install":
        try:  # the service starts only a home that exists
            res = install_service(cfg, mode=args.mode, dry_run=args.dry_run, begin=lambda: cfg.db_path.exists() or _world(args, existing=False).close())
        except (OSError, RuntimeError) as exc:
            print(f"The service was not started. {exc}", file=sys.stderr)
            return 1
        print(f"[{res['platform']}] Service file: {res['path']}")
        if res["kept"]:
            print(f"Kept from the earlier file{', but not shown here' if args.dry_run else ''}: {', '.join(res['kept'])}")
        if args.dry_run:
            print(res["content"])
        else:
            print("Installed and started 24/7 background service.")
            if res["platform"] == "macOS":
                print("It runs while you are logged in and the Mac is awake. Section 6a of docs/DEPLOY_VPS.md says which settings bring it back after a restart.")
        files = [Path(line.partition("=")[2].strip().strip('"').lstrip("-").replace("%h", str(Path.home()))) for line in res["kept"] if line.startswith("EnvironmentFile=")]
        given = {*res["kept"], *(name for file in files for name in _read_dotenv(file))}
        if alone := [name for name in cfg.only_in_this_shell() if name not in given]:
            print(f"Only this shell knows {', '.join(alone)}, and the service does not. What the home needs of it belongs into {Path(__file__).resolve().parents[1] / '.env'} "
                  "or into the settings of the page.")
        return 0
    if args.action == "uninstall":
        try:
            res = uninstall_service()
        except (OSError, RuntimeError) as exc:
            print(f"The service was not removed, and may still run. {exc}", file=sys.stderr)
            return 1
        print(f"Removed: {res['removed']}" if res.get("removed") else "Service was not installed.")
        return 0
    try:
        st = service_status()
    except (OSError, RuntimeError) as exc:
        print(f"The system does not say whether the service runs. {exc}", file=sys.stderr)
        return 1
    print(f"[{st['platform']}] Installed: {st['installed']} | Running: {st['running']} | Path: {st['path']}" + (f" | Home: {st['home']}" if st["home"] else ""))
    return 0


def cmd_computer(args: argparse.Namespace) -> int:
    w = _world(args, existing=args.action in ("allow", "deny", "revoke") or None)
    try:
        w.ensure_initialized()
        if args.action == "status":
            st = w.computer.status()
            print(json.dumps(st, indent=2, ensure_ascii=False))
            return 0
        if args.action == "allow":
            try:
                grant = w.computer.grant_access(args.value if args.value is not None else 30, granted_by="cli")
            except ValueError as exc:
                print(str(exc), file=sys.stderr)
                return 2
            print(f"Computer Use granted for {grant['minutes']} minutes to {w.names_of([grant['granted_to']])} (until {grant['until']} UTC).")
            return 0
        if args.action == "deny":
            denied = w.computer.deny_access()
            print(f"Computer Use denied to {w.names_of([denied['being_id']])}." if denied else "Nobody is asking for Computer Use.")
            return 0
        if args.action == "revoke":
            print(w.revoke_computer())
            return 0
        if args.action == "mode":
            if args.value not in ("ask", "always", "off"):
                print("Mode must be one of: ask, always, off", file=sys.stderr)
                return 1
            w.config.computer_use_mode = args.value
            w.config.save()
            w.computer.status()  # another mode ends a permission for some minutes
            print(f"Computer Use mode set to `{args.value}` in {w.config.config_path}")
            return 0
        if args.action == "backend":
            if args.value not in ("auto", "deskdive", "native"):
                print("Backend must be one of: auto, deskdive, native", file=sys.stderr)
                return 1
            w.config.computer_use_backend = args.value
            w.config.save()
            print(f"Computer Use backend set to `{args.value}` in {w.config.config_path}")
            return 0
        if args.action == "remote":
            val = "" if (not args.value or args.value.lower() == "off") else args.value.strip()
            w.config.computer_use_remote_url = val
            w.config.save()
            print(f"Remote Computer Use bridge set to `{val or '(disabled)'}` in {w.config.config_path}")
            if refusal := val and plain_http_refusal(val if "://" in val else f"http://{val}", "The token, her text and the pictures of the screen"):
                print(f"She cannot use it yet: {refusal}", file=sys.stderr)
            return 0
        return 1
    finally:
        w.close()


def cmd_computer_bridge(args: argparse.Namespace) -> int:  # it can also run on a computer without a home
    """Run an authenticated local Computer Use bridge (DeskDive or native OS) for a remote VPS/Android Anima."""
    import secrets
    from .tools.deskdive import create_bridge_server, find_deskdive_binary

    w = _world(args, existing=False)
    try:
        if not args.token:
            _which_token_counts(w.config, w.config.computer_use_token, "COMPUTER_USE_TOKEN", '"computer_use_token"')
        token = (args.token or w.config.get_computer_use_token()).strip()
        if not token:
            token = secrets.token_urlsafe(32)
            w.config.computer_use_token = token
            w.config.save()
            print("Generated new COMPUTER_USE_TOKEN and saved to the encrypted credential store.")
        srv = create_bridge_server(w.computer, token=token, host=args.host, port=args.port)
        addr, actual_port = srv.server_address
        backend = w.computer.active_local_backend()
        print(f"Anima Computer Use Bridge listening on http://{addr}:{actual_port}")
        print(f"Active desktop backend: {backend} (deskdive installed: {bool(find_deskdive_binary())})")
        print(f"Expose strictly inside Tailscale with: tailscale serve --bg --tcp {actual_port} tcp://{addr}:{actual_port}")
        print("Press Ctrl+C to stop.")
        try:
            srv.serve_forever()
        except KeyboardInterrupt:
            print("\nStopping Computer Use Bridge...")
        finally:
            srv.shutdown()
            srv.server_close()
        return 0
    finally:
        w.close()


def cmd_browser_bridge(args: argparse.Namespace) -> int:
    """Run an authenticated headless Chromium (Playwright) HTTP bridge for local/remote Anima hosts."""
    import secrets
    from .tools.browser import LocalPlaywrightController, create_browser_bridge_server, playwright_available

    cfg = Config.load(args.home)
    if not args.token:
        _which_token_counts(cfg, cfg.browser_bridge_token, "BROWSER_BRIDGE_TOKEN", '"browser_bridge_token"')
    token = (args.token or cfg.get_browser_bridge_token()).strip()
    if not token:
        token = secrets.token_hex(32)
        cfg.browser_bridge_token = token
        cfg.save()
        print("Generated new BROWSER_BRIDGE_TOKEN and saved to the encrypted credential store.")
    controller = LocalPlaywrightController(idle_timeout=float(args.idle_timeout))
    srv = create_browser_bridge_server(controller, token=token, host=args.host, port=args.port)
    addr, actual_port = srv.server_address
    print(f"Anima Browser Bridge listening on http://{addr}:{actual_port}")
    print(f"Playwright installed: {playwright_available()} (idle auto-close: {int(args.idle_timeout)}s)")
    print("Press Ctrl+C to stop.")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\nStopping Browser Bridge...")
    finally:
        srv.shutdown()
        srv.server_close()
        controller.close()
    return 0


def cmd_chatgpt(args: argparse.Namespace) -> int:
    from .providers.chatgpt import ChatGPTAuth

    cfg = Config.load(args.home)
    auth = ChatGPTAuth(cfg.home)
    action = args.action
    if action == "status":
        st = auth.status()
        if st["connected"]:
            print(f"ChatGPT subscription: Connected ({st['email'] or 'signed in'})")
        elif st.get("signed_in") and not st.get("plan_usage_enabled"):
            print(f"ChatGPT subscription: Signed in ({st['email'] or 'verified'}), but plan usage permission is NOT enabled.")
        else:
            print("ChatGPT subscription: Not connected. Run `anima chatgpt connect`.")
        if st.get("last_revoke_warning"):
            print(f"Warning: {st['last_revoke_warning']}", file=sys.stderr)
        return 0
    if action == "disconnect":
        res = auth.disconnect()
        if res.get("signed_out"):
            print(f"No ChatGPT sign-in was stored in this home ({cfg.home}), so nothing has been disconnected.")
        elif res.get("revoked"):
            print("Disconnected ChatGPT subscription (remote session revoked).")
        else:
            err = res.get("revoke_error") or "unknown error"
            print(
                f"Disconnected locally, but remote revocation was not confirmed ({err}). "
                "You can revoke access in ChatGPT Settings -> Usage.",
                file=sys.stderr,
            )
        return 0
    if action == "models":
        try:
            for m in auth.list_models():
                print(f"  - chatgpt:{m['id']}")
        except ProviderError as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 1
        return 0
    if action == "connect":
        import threading

        started = auth.begin_oauth(open_browser=not args.no_browser)
        print("Open this verification URL in your browser if it didn't open automatically:")
        print(started["url"])
        print(
            "\nWaiting for sign-in...\n"
            "(On a remote VPS without port-forwarding: after signing in, copy the final "
            "`http://127.0.0.1:...` URL from your browser address bar, paste it here, and press Enter.)"
        )
        submit = started.get("submit_callback_url")
        if callable(submit) and sys.stdin and sys.stdin.isatty():
            def _read_paste() -> None:
                while started["thread"].is_alive():
                    try:
                        line = sys.stdin.readline()
                    except Exception:
                        break
                    if not line:
                        break
                    if submit(line):
                        break
                    if line.strip():
                        print("This is not the address of this sign-in. Copy all of it after signing in with the link above. "
                              f"It begins with {started['redirect_uri']}", file=sys.stderr)
            threading.Thread(target=_read_paste, daemon=True).start()
        try:
            started["thread"].join()
        except KeyboardInterrupt:
            if callable(started.get("cancel")):
                started["cancel"]()
            print("\nCancelled.", file=sys.stderr)
            return 130
        get_result = started.get("get_result")
        res = get_result() if callable(get_result) else (auth.status().get("pending") or {})
        if res.get("state") == "connected":
            print(f"Connected ChatGPT subscription ({res.get('email') or 'verified'})!")
            print("Set it via: anima model chatgpt:gpt-6.2-sol   or   anima model --role fallback chatgpt:gpt-6.1-terra")
            return 0
        if res.get("state") == "plan_usage_disabled":
            print(f"Signed in, but ChatGPT plan usage was not enabled: {res.get('error')}", file=sys.stderr)
            return 1
        err = res.get("error") or "Sign-in did not complete."
        print(f"Failed: {err}", file=sys.stderr)
        return 1
    return 1


def cmd_telegram(args: argparse.Namespace) -> int:
    w = _world(args)
    try:
        if problem := wrong_setting((args.token or "").strip(), (args.chat_id or "").strip()):
            print(f"{problem} So nothing was saved.", file=sys.stderr)
            return 1
        if args.token:
            w.config.telegram_bot_token = args.token.strip()
        else:
            _which_token_counts(w.config, w.config.telegram_bot_token, "TELEGRAM_BOT_TOKEN", '"telegram_bot_token"')
        if args.chat_id:
            w.config.telegram_chat_id = args.chat_id.strip()
        tg = TelegramBridge(w)
        if not tg.enabled:
            w.config.save()
            print("Telegram token not set. Use: anima telegram --token <BOT_TOKEN>")
            return 0
        try:
            me = tg.verify_bot()
        except Exception as exc:
            print(f"Telegram verification failed: {exc}", file=sys.stderr)
            damaged = isinstance(exc, (http.client.InvalidURL, UnicodeError))  # e.g. a space or "…" inside
            if damaged or getattr(exc, "code", None) in (401, 404):
                print("Telegram does not know this token, so nothing was saved.", file=sys.stderr)
            else:
                w.config.save()  # setting up offline is fine
            return 1
        w.config.save()
        user = (me.get("result") or {}).get("username") or "unknown"
        print(f"Telegram bot verified: @{user} (chat_id: {w.config.telegram_chat_id or 'auto-pair on first message'})")
        return 0
    finally:
        w.close()


def _which_token_counts(cfg: Config, saved: str, variable: str, entry: str) -> None:
    """What is saved counts first, also the token that the first start of a bridge has made. Another one that is entered in .env would be ignored without a word."""
    if saved.strip() and (other := cfg._lookup_env_or_dotenv(variable)) and other != saved.strip():
        print(f"{cfg.config_path} has {entry}, which counts before the other one in {variable}. If that one is meant, remove {entry} from the file. "
              "This is noticed at the next start.", file=sys.stderr)


def cmd_server_mode(args: argparse.Namespace) -> int:
    cfg = Config.load(args.home)
    if args.state == "status":
        print(f"Server mode: {'ON' if cfg.server_mode else 'OFF'} ({cfg.config_path})")
        return 0
    cfg.server_mode = args.state == "on"
    cfg.save()
    print(f"Server mode set to {'ON' if cfg.server_mode else 'OFF'} in {cfg.config_path}")
    return 0


def cmd_cli_agents(args: argparse.Namespace) -> int:
    from .core.cli_agents import AGENTS, installed, why_not

    cfg = Config.load(args.home)
    if args.action == "login":
        from .core.agent_profiles import terminal_login
        if not args.name or os.name == "nt":
            raise SystemExit("Choose an agent CLI on macOS, Linux or Termux.")
        return terminal_login(cfg, args.name, check_home=lambda: _check_database(cfg, True))
    if args.action in ("allow", "deny"):
        if not args.name:
            print(f"Name one of: {', '.join(AGENTS)}.", file=sys.stderr)
            return 2
        cfg.cli_agents = [one for one in cfg.cli_agents if one != args.name] + [args.name] * (args.action == "allow")
        cfg.cli_agents_full_access = [one for one in cfg.cli_agents_full_access if one != args.name] + [args.name] * (args.action == "allow" and args.full_access)
        cfg.save()
    elif args.action == "off":
        cfg.cli_agents, cfg.cli_agents_full_access = [], []
        cfg.save()
    print(f"Agent CLIs: {'ON' if cfg.cli_agents and cfg.server_mode else 'OFF'} ({cfg.config_path})")
    for name, agent in AGENTS.items():
        full = name in cfg.cli_agents and name in cfg.cli_agents_full_access
        print(f"- {name} ({agent.title}): {installed(agent, cfg.home) or 'not installed'}, "
              + (why_not(cfg, name) or ("allowed with FULL ACCESS" if full else "allowed, writes only in the folder of its task")))
        if full:
            print("  It asks nobody and can read, change and send everything that your account can, also the letters and keys of this home.")
    return 0


def cmd_pause(args: argparse.Namespace, paused: bool) -> int:
    w = _world(args, existing=True)
    try:
        w.set_paused(paused)
        print("Home paused." if paused else "Home resumed.")
        return 0
    finally:
        w.close()


def cmd_wait_sleep(args: argparse.Namespace) -> int:
    """Wait for sleeping residents and for active jobs, deliveries and LoRA training to finish."""
    cfg = Config.load(args.home)
    _need_home(cfg, True)  # over SSH the usual variables are not always set
    w = _world(args)
    try:
        deadline, told = time.monotonic() + float(args.timeout), False
        while True:
            active = w.work_in_progress()
            if not active:
                print("All beings are sleeping. No active background tasks, email sends or LoRA training.")
                return 0
            if not told and not w.runs_elsewhere():
                told = True
                print(f"Waiting for {', '.join(active)}, although the home does not seem to run. If you have stopped it, press Ctrl+C and go on: what was cut off "
                      "goes on after the next start, except background tasks. She is told of those and can begin them again. "
                      "If not, just wait: a build from before December 2026 does not show that it runs.", file=sys.stderr, flush=True)
            if time.monotonic() >= deadline:
                print("Timed out waiting for " + ", ".join(active), file=sys.stderr)
                return 1
            time.sleep(2.0)
    finally:
        w.close()


def cmd_release_note(args: argparse.Namespace) -> int:
    """Queue a factual update note delivered once on the being's next natural waking."""
    w = _world(args)
    try:
        w.ensure_initialized()
        text = " ".join(args.message).strip()
        key = "release_note:" + ("all" if args.being == "all" else _resident_id(w, args.being))
        with w.store.tx() as c:
            w.store.kv_set(key, text)
            if args.being == "all":  # an update script can leave the same words each time
                c.execute("DELETE FROM kv WHERE key LIKE 'release_note_seen:%'")
        if text:
            print(f"Queued release note for `{args.being}` (will appear on next natural wake).")
        else:
            print(f"Cleared release note for `{args.being}`.")
        return 0
    finally:
        w.close()


def cmd_doctor(args: argparse.Namespace) -> int:
    cfg, w = Config.load(args.home), None
    _need_home(cfg)
    try:
        try:
            if _is_lost(cfg):
                raise sqlite3.DatabaseError("it is missing or empty")
            w = World(cfg)
            said = w.store.query_one("PRAGMA quick_check(1)")["quick_check"]
        except sqlite3.OperationalError as exc:  # for example locked, or no rights
            print(f"[FAIL] Home database {cfg.db_path}: {exc}", file=sys.stderr)
            return 1
        except sqlite3.DatabaseError as exc:  # too damaged to be opened
            said = str(exc)
        if said != "ok":
            print(f"[FAIL] Home database {cfg.db_path} is damaged: {' '.join(said.split())}", file=sys.stderr)
            sound = next((copy for copy in _copies(cfg) if not damage_in(copy)), None)
            print(f"       Newest sound daily copy: {sound or f'none in {cfg.backups_dir}'}", file=sys.stderr)
            if sound:  # an old -wal file that stays there would be written into the copy. By the name of the folder the bot knows that letters are lost
                print(f"       To go back to it: stop the home, move anima.db, anima.db-wal and anima.db-shm to a new folder "
                      f"{cfg.home / time.strftime('damaged-%Y%m%d-%H%M%S')}, and copy this file to {cfg.db_path}.", file=sys.stderr)
            return 1
        being = w.ensure_initialized()
        print(f"[OK] Home database: {w.config.db_path}")
        print(f"[OK] Primary being: {being['name']} ({being['model']})")
        if (zone := str(cfg.user_timezone or "").strip()) and not find_zone(zone):
            print(f"[WARN] The time zone '{zone}' of config.json is unknown here, so the clock of this computer counts. {ZONES}", file=sys.stderr)
        elif not zone and not find_zone("UTC"):  # so there are none at all
            print(f"[WARN] No time zone is known here, so calendar entries that name one are left out. {ZONES}", file=sys.stderr)
        local = w.router.discover_local_models()
        print(f"[INFO] Local models reachable: {len(local)}")
        for m in local:
            print(f"       - {m['spec']} ({m['base_url']})")
        if args.live:
            print(f"[LIVE] Testing completion on `{being['model']}`...")
            provider = parse_model_spec(being["model"]).provider
            settings = cfg.provider_settings(provider)
            _which_token_counts(cfg, str(cfg.api_keys.get(provider) or settings.get("api_key") or ""), settings.get("api_key_env") or "",
                                f'the key of "{provider}"')
            try:
                reply = w.router.complete(
                    being["model"],
                    system="Reply with one short sentence confirming you can hear this check.",
                    messages=[{"role": "user", "text": "Ping — are you reachable?"}],
                    tools=[],
                )
                if not reply.text.strip():
                    raise ProviderError(f"the model has answered with nothing ({reply.stop_reason})")
                print(f"[OK] Live response: {reply.text[:200]}")
            except ProviderError as exc:
                print(f"[FAIL] Live model check failed: {exc}", file=sys.stderr)
                return 1
            if w.embeddings.enabled:
                if not w.embeddings.embed("Ping"):
                    print(f"[FAIL] The embedding model `{w.embeddings.model_spec}` gives no vector: {w.embeddings.problem}", file=sys.stderr)
                    return 1
                print(f"[OK] Embedding model: {w.embeddings.model_spec}")
        return 0
    finally:
        if w:
            w.close()


def cmd_skills(args: argparse.Namespace) -> int:
    from .tools.skills import SkillManager

    world = _world(args)
    try:
        b = world.get_being(args.being)
        if not b:
            print("Unknown or ambiguous resident. Use the resident ID.", file=sys.stderr)
            return 2
        bid = b["id"]
        sm = SkillManager(world.config.rooms_dir, bid)
        items = sm.list_skills(include_archived=bool(args.all))
        if not items:
            print("No saved skills yet.")
            return 0
        for s in items:
            print(f"- {s['slug']} [{s['status']}] — {s['name']}: {s['summary']} (triggers: {', '.join(s['triggers']) or '-'})")
        return 0
    finally:
        world.close()


def cmd_peer(args: argparse.Namespace) -> int:
    world = _world(args)
    try:
        if args.action == "list":
            peers = world.federation.list_peers()
            if not peers:
                print("No federation peers configured.")
                return 0
            for p in peers:
                print(f"- {p['name']} -> {p['url']} ({'on' if p['enabled'] else 'off'}, last seen: {p.get('last_seen_at') or 'never'})")
            return 0
        if args.action == "add":
            if not args.name or not args.url:
                print("Provide --name and --url.")
                return 2
            try:
                p = world.federation.add_peer(name=args.name, url=args.url, token_env=args.token_env)
            except ValueError as exc:
                print(str(exc), file=sys.stderr)
                return 2
            print(f"Added peer '{p['name']}' -> {p['url']}")
            return 0
        if args.action == "remove":
            if not args.name:
                print("Provide --name.")
                return 2
            ok = world.federation.remove_peer(args.name)
            print("Removed." if ok else "Peer not found.")
            return 0 if ok else 1
        if args.action == "ping":
            if not args.name:
                print("Provide --name.")
                return 2
            res = world.federation.ping_peer(args.name)
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0 if res.get("ok") else 1
        return 2
    finally:
        world.close()


def cmd_monitor(args: argparse.Namespace) -> int:
    world = _world(args)
    try:
        b = world.get_being(args.being)
        if not b:
            print("Unknown or ambiguous resident. Use the resident ID.", file=sys.stderr)
            return 2
        bid = b["id"]
        if args.action == "list":
            mons = world.monitors.list_monitors(bid)
            if not mons:
                print("No monitors configured.")
                return 0
            for m in mons:
                print(" - ".join(filter(None, (f"- #{m['id']} [{m['kind']}] {m['name']} ({'on' if m['enabled'] else 'off'}, every {m['interval_minutes']}m, "
                                               f"last: {m.get('last_checked_at') or 'never'})", world.monitors.last_look(m)))))
            return 0
        if args.action == "signals":
            sigs = world.monitors.recent_signals(bid, limit=20)
            if not sigs:
                print("No life signals yet.")
                return 0
            for s in sigs:
                state = "pending"
                if s.get("consumed_at"):
                    state = "delivered" if s.get("episode_id") else "withdrawn"
                plain = re.sub(r"</?untrusted_[a-z_]+[^<>]*>", "", s["summary"])  # the frame is for the resident
                print(f"- #{s['id']} [{s['severity']}/{s['category']}] ({state}) {s['title']}")
                print(textwrap.indent("\n".join(line for line in plain.splitlines() if line.strip()), "    "))
            return 0
        if args.action == "tick":
            res = world.monitors.tick_due(being_id=bid)
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0
        return 2
    finally:
        world.close()


def cmd_approvals(args: argparse.Namespace) -> int:
    world = _world(args)
    try:
        if args.action == "list":
            if args.id is not None:
                item = world.approvals.get(args.id)
                if not item:
                    print("Approval not found.", file=sys.stderr)
                    return 1
                items = [item]
            else:
                items = world.approvals.list(status=None if args.all else "pending", limit=-1)
            if not items:
                print("No approvals found.")
                return 0
            for a in items:
                print(f"- #{a['id']} [{a['status']}] {a['being_id']} ({a['action_type']}) {a['summary']}")
                preview = world.approvals.format_payload_preview(a)
                if preview:
                    for ln in preview.splitlines():
                        print(f"    {ln}")
            return 0
        if args.action in ("approve", "reject"):
            if not args.id:
                print("Provide approval ID.")
                return 2
            res = world.approvals.decide(int(args.id), approve=(args.action == "approve"), decided_by="cli")
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0 if res.get("ok") else 1
        return 2
    finally:
        world.close()


def cmd_briefing(args: argparse.Namespace) -> int:
    world = _world(args)
    try:
        b = world.get_being(args.being)
        if not b:
            print("Unknown or ambiguous resident. Use the resident ID.", file=sys.stderr)
            return 2
        bid = b["id"]
        res = world.proactive.trigger_briefing(bid, wake_now=True, manual=True)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        if world.is_paused():
            print("The home is paused, so the briefing comes after `anima resume`.", file=sys.stderr)
        if args.wake:
            signal = res["signal"]
            if not signal.get("created"):
                print("Briefing was not queued.")
                return 1
            ep = world.wake_being(bid, "pending", signal_id=signal["id"])
            if not ep.get("ok"):
                print(f"Briefing failed: {ep.get('error', 'unknown error')}")
                return 1
            if ep.get("skipped"):
                print(f"Briefing wake skipped: {ep['skipped']}")
                return 0 if ep["skipped"] == "already_handled" else 1
            if world.store.query_one("SELECT id FROM life_signals WHERE id=? AND consumed_at IS NULL", (signal["id"],)):
                print("Briefing is still queued.")
                return 1
            print(f"Briefing episode done: {ep.get('summary', '')}")
        return 0
    finally:
        world.close()


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="anima", description="Anima — a clean home for autonomous digital beings")
    p.add_argument("--home", help="Path to Anima home directory (default: ANIMA_HOME or OS app data dir)")
    sub = p.add_subparsers(dest="cmd", required=True)

    s_init = sub.add_parser("init", help="Initialize a new Anima home and primary being")
    s_init.add_argument("--name", help="Initial name (default Anima; she can change it herself)")
    s_init.add_argument("--model", help="Initial model spec (e.g. unsloth:dspark-Inkling-2-Mini-Q8_0.gguf)")
    s_init.add_argument("--wake", action="store_true", help="Run her first waking immediately")
    s_init.set_defaults(func=cmd_init)

    s_ui = sub.add_parser("ui", help="Start the live Web UI and background home pulse")
    s_ui.add_argument("--host", help="Bind host (default 127.0.0.1). The page has no password: everybody who reaches another address can read and decide everything")
    s_ui.add_argument("--port", type=int, help="Bind port (default 8420)")
    s_ui.add_argument("--no-browser", action="store_true", help="Do not auto-open browser")
    s_ui.add_argument("--existing", action="store_true", help=(existing := "Do not begin a new home if there is none, for example because its disk is missing. Services start so"))
    s_ui.set_defaults(func=cmd_ui)

    s_run = sub.add_parser("run", help="Run Anima headless (background pulse + Telegram)")
    s_run.add_argument("--existing", action="store_true", help=existing)
    s_run.set_defaults(func=cmd_run)

    s_say = sub.add_parser("say", help="Send a letter (or /model command) to a being and print her reply")
    s_say.add_argument("--to", default="primary", help="Being ID or name (default: primary)")
    s_say.add_argument("message", nargs="*", help="Message text (or pipe via stdin)")
    s_say.set_defaults(func=cmd_say)

    s_model = sub.add_parser("model", help="Show or switch language model (primary / background / fallback)")
    s_model.add_argument("spec", nargs="?", help="Model spec (provider:model) or 'off' for background/fallback")
    s_model.add_argument("--role", choices=["primary", "background", "fallback"], default="primary", help="Which model circuit to set")
    s_model.add_argument("--being", default="primary", help="Target being ID or name")
    s_model.add_argument("--all", action="store_true", help="Apply to all beings in the home")
    s_model.set_defaults(func=cmd_model)

    s_models = sub.add_parser("models", help="List detected local models and cloud providers")
    s_models.set_defaults(func=cmd_models)

    s_status = sub.add_parser("status", help="Show home and resident status")
    s_status.set_defaults(func=cmd_status)

    s_wake = sub.add_parser("wake", help="Wake a being immediately")
    s_wake.add_argument("--being", default="primary", help="Being ID or name")
    s_wake.set_defaults(func=cmd_wake)

    s_dream = sub.add_parser("dream", help="Run sleep consolidation (dreaming) now")
    s_dream.add_argument("--being", default="primary", help="Being ID or name")
    s_dream.set_defaults(func=cmd_dream)

    s_lint = sub.add_parser("lint", help="Inspect memory & notes graph hygiene (broken links, orphans, duplicates, stale caveats)")
    s_lint.add_argument("--being", default="primary", help="Being ID or name")
    s_lint.add_argument("--json", action="store_true", help="Output structured JSON report")
    s_lint.set_defaults(func=cmd_lint)

    s_journal = sub.add_parser("journal", help="Show recent wake episodes")
    s_journal.add_argument("--being", default="primary", help="Being ID or name")
    s_journal.add_argument("--limit", type=int, default=10, help="Number of episodes")
    s_journal.set_defaults(func=cmd_journal)

    s_lora = sub.add_parser("export-lora", help="Export lived history as a LoRA JSONL dataset (Unsloth / mlx-lm)")
    s_lora.add_argument("--being", default="primary", help="Being ID or name")
    s_lora.set_defaults(func=cmd_export_lora)

    s_tlora = sub.add_parser("train-lora", help="Export & train a personal LoRA adapter via mlx-lm")
    s_tlora.add_argument("--being", default="primary", help="Being ID or name")
    s_tlora.add_argument("--base-model", help="Base MLX/HF model path (defaults to config.lora_base_model)")
    s_tlora.add_argument("--iters", type=int, default=120, help="Training iterations (default: 120)")
    s_tlora.set_defaults(func=cmd_train_lora)

    s_svc = sub.add_parser("service", help="Install, inspect, or remove 24/7 background service (LaunchAgent / systemd)")
    s_svc.add_argument("action", choices=["install", "uninstall", "status"], help="Service action")
    s_svc.add_argument("--mode", choices=["ui", "run"], default="ui", help="Run Web UI + Telegram ('ui') or headless ('run')")
    s_svc.add_argument("--dry-run", action="store_true", help="Print generated plist/unit file without installing")
    s_svc.set_defaults(func=cmd_service)

    s_cu = sub.add_parser("computer", help="Manage Computer Use (GUI screen & input control) permissions and backend")
    s_cu.add_argument("action", choices=["status", "allow", "deny", "revoke", "mode", "backend", "remote"], help="Action")
    s_cu.add_argument("value", nargs="?", help="Minutes for 'allow', mode, backend ('auto'|'deskdive'|'native'), or remote URL/'off'")
    s_cu.set_defaults(func=cmd_computer)

    s_cb = sub.add_parser("computer-bridge", help="Run authenticated local desktop bridge (DeskDive/native) for a remote VPS/Android Anima")
    s_cb.add_argument("--host", default="127.0.0.1", help="Bind host (default 127.0.0.1)")
    s_cb.add_argument("--port", type=int, default=8425, help="Bind port (default 8425)")
    s_cb.add_argument("--token", help="Bearer token (defaults to COMPUTER_USE_TOKEN or auto-generated)")
    s_cb.set_defaults(func=cmd_computer_bridge)

    s_bb = sub.add_parser("browser-bridge", help="Run authenticated headless Playwright browser bridge for local/remote Anima hosts")
    s_bb.add_argument("--host", default="127.0.0.1", help="Bind host (default 127.0.0.1)")
    s_bb.add_argument("--port", type=int, default=8426, help="Bind port (default 8426)")
    s_bb.add_argument("--token", help="Bearer token (defaults to BROWSER_BRIDGE_TOKEN or auto-generated)")
    s_bb.add_argument("--idle-timeout", type=float, default=300.0, help="Seconds of inactivity before closing Chromium (default 300)")
    s_bb.set_defaults(func=cmd_browser_bridge)

    s_cgpt = sub.add_parser("chatgpt", help="Connect or manage ChatGPT / Codex subscription (OAuth)")
    s_cgpt.add_argument("action", choices=["connect", "status", "models", "disconnect"], help="Action")
    s_cgpt.add_argument("--no-browser", action="store_true", help="Print verification URL instead of opening browser")
    s_cgpt.set_defaults(func=cmd_chatgpt)

    s_tg = sub.add_parser("telegram", help="Configure and verify Telegram bot bridge")
    s_tg.add_argument("--token", help="Telegram bot token")
    s_tg.add_argument("--chat-id", help="Allowed Telegram chat ID (optional; auto-pairs if blank)")
    s_tg.set_defaults(func=cmd_telegram)

    s_sm = sub.add_parser("server-mode", help="Enable, disable, or inspect Server Mode (shell & self-code tools)")
    s_sm.add_argument("state", choices=["on", "off", "status"], help="Desired state")
    s_sm.set_defaults(func=cmd_server_mode)

    s_ca = sub.add_parser("cli-agents", help="Choose which agent CLIs (Claude Code, Codex, ...) residents may start as background tasks (off by default)")
    s_ca.add_argument("action", nargs="?", choices=["status", "allow", "deny", "off", "login"], default="status", help="Action (default: status)")
    s_ca.add_argument("name", nargs="?", choices=["claude", "codex", "agy", "qwen", "opencode"], help="Which CLI (for allow/deny/login)")
    s_ca.add_argument("--full-access", action="store_true", help="Switch off the CLI's own limits. It can then do all that your account can")
    s_ca.set_defaults(func=cmd_cli_agents)

    s_pause = sub.add_parser("pause", help="Pause all wakings safely")
    s_pause.set_defaults(func=lambda a: cmd_pause(a, True))

    s_resume = sub.add_parser("resume", help="Resume wakings")
    s_resume.set_defaults(func=lambda a: cmd_pause(a, False))

    s_ws = sub.add_parser("wait-sleep", help="Wait for sleep, background tasks, email sends and LoRA training before restarting")
    s_ws.add_argument("--timeout", type=int, default=300, help="Max seconds to wait (default: 300)")
    s_ws.set_defaults(func=cmd_wait_sleep)

    s_rn = sub.add_parser("release-note", help="Leave a factual update note seen once on the next natural waking")
    s_rn.add_argument("--being", default="all", help="Target being ID, name or 'all' (default: all)")
    s_rn.add_argument("message", nargs="*", help="Update note text (omit to clear)")
    s_rn.set_defaults(func=cmd_release_note)

    s_doc = sub.add_parser("doctor", help="Check home health and optionally test live model")
    s_doc.add_argument("--live", action="store_true", help="Send a live ping to the configured model")
    s_doc.set_defaults(func=cmd_doctor)

    s_sk = sub.add_parser("skills", help="List saved playbooks in room/skills/")
    s_sk.add_argument("--being", default="primary", help="Being ID or name")
    s_sk.add_argument("--all", action="store_true", help="Include archived skills")
    s_sk.set_defaults(func=cmd_skills)

    s_peer = sub.add_parser("peer", help="Manage federated Tailscale Anima peers")
    s_peer.add_argument("action", choices=["list", "add", "remove", "ping"], help="Peer action")
    s_peer.add_argument("--name", help="Peer name (e.g. 'peer-home')")
    s_peer.add_argument("--url", help="Peer federation listener URL (e.g. http://100.x.y.z:8427 in Tailscale, https:// elsewhere)")
    s_peer.add_argument("--token-env", help="Env var holding the federation token (default: FEDERATION_TOKEN, or the one that the peer already has)")
    s_peer.set_defaults(func=cmd_peer)

    s_mon = sub.add_parser("monitor", help="Inspect sleep-active monitors and life signals")
    s_mon.add_argument("action", choices=["list", "signals", "tick"], help="Monitor action")
    s_mon.add_argument("--being", default="primary", help="Being ID or name")
    s_mon.set_defaults(func=cmd_monitor)

    s_app = sub.add_parser("approvals", help="Inspect or decide Human-in-the-Loop approval requests")
    s_app.add_argument("action", choices=["list", "approve", "reject"], help="Approval action")
    s_app.add_argument("id", nargs="?", type=int, help="Approval ID to inspect, approve or reject")
    s_app.add_argument("--all", action="store_true", help="Show decided approvals too")
    s_app.set_defaults(func=cmd_approvals)

    s_br = sub.add_parser("briefing", help="Compile and queue a morning briefing now")
    s_br.add_argument("--being", default="primary", help="Being ID or name")
    s_br.add_argument("--wake", action="store_true", help="Run the briefing wake episode synchronously")
    s_br.set_defaults(func=cmd_briefing)

    return p


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="replace")  # a terminal of another country may lack a sign
    if args.cmd in ("ui", "run", "computer-bridge", "browser-bridge", "chatgpt") and hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(line_buffering=True)  # so that the log of a service shows each line at once, and has it after a stop
    logging.lastResort.setFormatter(_HarmlessLog())  # it writes the warnings to stderr, as nothing here sets up another handler
    try:
        code = int(args.func(args))
        if sys.stdout:  # it can be closed, as with `anima pause >&-`
            sys.stdout.flush()
        return code
    except BrokenPipeError:  # the reader has seen enough, as `head` and `grep -q` do
        os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
        return 0
    except sqlite3.DatabaseError as exc:
        if type(exc) is not sqlite3.DatabaseError:  # for example locked, or no rights
            raise
        print(f"anima {args.cmd}: the database {Config.load(args.home).db_path} is damaged ({exc}). `anima doctor` names the newest sound daily copy "
              "and says how to go back to it.", file=sys.stderr)
        return 1
    except OSError as exc:
        if args.cmd not in ("computer-bridge", "browser-bridge") or exc.filename or exc.errno not in (
                errno.EADDRINUSE, errno.EADDRNOTAVAIL, errno.EACCES):
            raise
        print(f"anima {args.cmd}: {args.host}, port {args.port} cannot be used: {exc.strerror}. Maybe a bridge runs already. `--port` takes another one.", file=sys.stderr)
        return 1
    except (ValueError, OverflowError) as exc:  # OverflowError: a port above 65535
        # One line is enough for an unknown resident or a model without a name. A damaged file (a kind of ValueError
        # too) says more with the trace, and so does the log of a service.
        if type(exc) not in (ValueError, OverflowError) or args.cmd in ("ui", "run"):
            raise
        print(f"anima {args.cmd}: {exc}", file=sys.stderr)
        return 2
