"""Headless Playwright browser tool + authenticated remote browser bridge for Anima.

Core Anima stays zero-dependency: `playwright` is strictly optional.
- When `playwright` is installed locally (and no remote bridge is configured),
  `BrowserManager` runs a dedicated-thread headless Chromium instance with
  per-session isolated contexts, automatic idle shutdown, and strict SSRF guards.
- When `BROWSER_BRIDGE_URL` (e.g. a locked-down SSH tunnel to a VPS running
  `anima browser-bridge`) is configured, calls route transparently over HTTP
  with constant-time Bearer token auth — letting lightweight hosts like Android
  Termux use a full Chromium browser too.
"""

from __future__ import annotations

import base64
import contextlib
import hmac
import importlib.util
import ipaddress
import json
import logging
import queue
import re
import socket
import ssl
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from .deskdive import BridgeHTTPServer
from .web import _LOCAL_SUFFIXES, _REBINDING_SUFFIXES, _is_public_ip, _is_public_url, plain_http_refusal, proxy_handlers

MAX_PICTURE_HEIGHT = 4000
_TO_PRESS = ("button", "link", "tab", "menuitem", "menuitemcheckbox", "menuitemradio", "option", "switch", "treeitem")
_FIELDS = "input, textarea, select, [contenteditable]"
_NO_HEADING = ":not(:is(h1, h2, h3, h4, h5, h6), :is(h1, h2, h3, h4, h5, h6) *)"
# With whatever stands beside the words in it, like the name of an icon or a number. A heading can also hold the anchor to which a link leads.
_MADE_TO_PRESS = ", ".join(["a:not([name], :is(h1, h2, h3, h4, h5, h6) [id])", "button", "summary", *(f'[role="{role}"]' for role in _TO_PRESS)])
# These can also be a whole table that scrolls, or the page. A heading gets the focus for readers of the screen.
_MAYBE_TO_PRESS = '[onclick], [tabindex="0"]:not(h1, h2, h3, h4, h5, h6)'

log = logging.getLogger("anima.browser")

_DOM_INSPECT_JS = r"""
() => {
  // The elements that a site has made itself can keep their text and buttons to themselves, in a root of their own.
  const roots = [document];
  for (const root of roots) for (const el of root.querySelectorAll('*')) if (el.shadowRoot) roots.push(el.shadowRoot);
  const every = (which) => roots.flatMap((root) => [...root.querySelectorAll(which)]);
  every('[data-anima-ref]').forEach(el => el.removeAttribute('data-anima-ref'));
  // A second window is blocked, so a link or a form that asks for one would do nothing. A frame of the page keeps its name.
  for (const name of ['target', 'formtarget'])
    for (const el of every(`[${name}]`))
      if (!document.getElementsByName(el.getAttribute(name)).length) el.setAttribute(name, '_self');

  const selectors = 'a[href], button, input, textarea, select, ' + ['button', 'link', 'textbox', 'searchbox', 'checkbox', 'radio', 'switch'].map((role) => `[role="${role}"]`);
  const nodes = every(selectors);
  const items = [];
  let ref = 1, more = 0;
  for (const el of nodes) {
    const style = window.getComputedStyle(el);
    if (!style || style.visibility === 'hidden' || style.display === 'none' || style.opacity === '0') continue;
    const rect = el.getBoundingClientRect();
    if (rect.width < 4 || rect.height < 4) continue;
    if (ref > 40 || rect.bottom < 0 || rect.top > window.innerHeight * 2.5) { more += 1; continue; }

    el.setAttribute('data-anima-ref', String(ref));
    const tag = el.tagName.toLowerCase();
    const role = el.getAttribute('role') || '';
    const type = (el.getAttribute('type') || '').toLowerCase();
    let kind = tag === 'a' ? 'link' : (tag === 'input' ? (type ? `input:${type}` : 'input') : (role || tag));
    const field = tag === 'select' || tag === 'textarea' || tag === 'input' && !['button', 'submit', 'reset', 'image'].includes(type);
    const named = field ? [...(el.labels || [])].map((one) => {  // without the entries of a list that stands inside it
      const copy = one.cloneNode(true);
      for (const inner of copy.querySelectorAll('select, textarea, input, button')) inner.remove();
      return copy.textContent;
    }).join(' ') : '';
    let label = (field
      ? el.getAttribute('aria-label') || named.trim() || el.getAttribute('placeholder') || el.title || el.name
      : el.innerText || el.value || el.getAttribute('aria-label') || el.title || ''
    ).replace(/\s+/g, ' ').trim().slice(0, 80);
    const chosen = ['checkbox', 'radio'].includes(type) ? el.checked : el.getAttribute('aria-checked') && el.getAttribute('aria-checked') === 'true';
    if (typeof chosen === 'boolean') label += chosen ? ' (chosen)' : ' (not chosen)';
    else if (tag === 'select') label += ` = ${[...el.selectedOptions].map((one) => one.label).join(', ')} (one of: ${[...el.options].map((one) => one.label).join(' | ').slice(0, 300)})`;
    else if (field && el.value && type !== 'password') label += ` = ${el.value.slice(0, 80)}`;
    let href = tag === 'a' ? String(el.href.baseVal ?? el.href) : '';  // within a picture (SVG) it is an object
    if (href.length > 2048) href = '(too long for open, so click it)';
    items.push({ ref, kind, label, href });
    ref += 1;
  }
  // Between two cells of a table stands a tab, also behind an empty one. In a listing it is only an indent.
  const gone = (one) => one && (window.getComputedStyle(one).display === 'none' || one.parentElement?.shadowRoot && !one.assignedSlot  // it has no place there yet
    || gone(one.assignedSlot ?? one.parentElement ?? one.getRootNode().host));
  const own = roots.slice(1).filter((root) => !gone(root.host)).map((root) => [root.host.getBoundingClientRect().top, [...root.children].filter((one) => window.getComputedStyle(one).display !== 'none')
    .map((one) => one.innerText).join('\n')]).sort(([one], [other]) => one - other);
  let shown = [document.body ? document.body.innerText : '', ...own.map(([, text]) => text)].join('\n');
  for (const table of every('table')) {
    const all = table.innerText;  // a cell that is not shown gives its source instead, which does not stand here
    const listing = [...table.querySelectorAll('td, th')].some((cell) => !cell.querySelector('table') && /\t.*\S|\S.*\t/.test(cell.innerText) && all.includes(cell.innerText));
    if (!listing) shown = shown.replace(all, (rows) => rows.replace(/\t/g, ' | ').replace(/ {2,}/g, ' '));
  }
  const bodyText = shown.replace(/\n{3,}/g, '\n\n').trim();
  return {
    url: location.href,
    title: (document.title || '').trim(),
    elements: items,
    more,
    frames: every('iframe').filter((one) => one.offsetWidth * one.offsetHeight > 100000 && /^https?:.{1,2000}$/.test(one.src))
      .map((one) => one.src).slice(0, 3),  // the small ones are advertisements
    text: bodyText.slice(0, 200000),
    missing: Math.max(0, bodyText.length - 200000),
  };
}
"""


def playwright_available() -> bool:
    """Return True if the optional `playwright` package is importable."""
    try:
        return importlib.util.find_spec("playwright") is not None
    except Exception:
        return False


# Chromium itself opens none of these, whatever a page does. It holds a pattern against the host and then against "host:port", and `?` is one
# character or none. So only an IPv6 address has two colons, and `10.???.???.???` is an address, but not the site 10.example.org.
_CLOSED_TO_PAGES = (
    *(name + dot for name in ("localhost", *(f"*{end}" for end in (*_LOCAL_SUFFIXES, *_REBINDING_SUFFIXES, ".ts.net"))) for dot in ("", ".")),
    *(f"{net}.???.???" for net in ("0.???", "10.???", "127.???", "169.254", "192.168",
                                   *(f"172.{n}" for n in range(16, 32)), *(f"100.{n}" for n in range(64, 128)))),
    "*:*:*")


def _proxies() -> list[tuple[str, int]]:
    """Host and port of the configured proxies, which are often at an address inside."""
    found = []
    for name, url in urllib.request.getproxies().items():
        try:
            parts = urllib.parse.urlsplit(url if "://" in url else f"http://{url}")
            if name != "no" and parts.hostname:
                found.append((parts.hostname, parts.port or {"http": 80, "https": 443}.get(parts.scheme, 1080)))
        except ValueError:  # no address at all
            pass
    return found


def _resolver_rules() -> str:
    """The first rule that fits counts. Chromium looks for its proxy by them, too, so that one comes first. Public IPv6 begins with 2 or 3."""
    proxies = [f"[{host}]:{port}" if ":" in host else f"{host}:{port}" for host, port in _proxies()]
    return ",".join(["EXCLUDE 2*:*:*", "EXCLUDE 3*:*:*", *(f"MAP {proxy} {proxy}" for proxy in proxies),
                     *(f"MAP {name} ~NOTFOUND" for name in _CLOSED_TO_PAGES)])


def _leads_inside(url: str, *, look_up: bool = False) -> str:
    """Why a page must not lead to this address, or nothing. The home, too, has a page on this computer."""
    try:
        parts = urllib.parse.urlsplit(url)
        host = (parts.hostname or "").rstrip(".")
    except ValueError:
        return "Malformed URL."
    if parts.scheme in ("data", "blob", "about", "chrome-error"):
        return ""
    if host.endswith(".ts.net"):
        return "Tailscale addresses cannot be opened."
    ok, reason = _is_public_url(f"{parts.scheme}://{parts.netloc}/", resolve_dns=look_up)
    return "" if ok else reason


def _is_private_host_fast(url: str) -> bool:
    """For every request that a page makes, so names are not looked up."""
    return bool(_leads_inside(url))


def _came_from_inside(response: Any) -> bool:
    """Chromium looks a name up by itself, and a DNS server can give it another address than us. This is about the one that has answered."""
    server = response.server_addr()
    if not server or _is_public_ip(ipaddress.ip_address(server["ipAddress"].strip("[]"))):
        return False
    parts = urllib.parse.urlsplit(response.url)
    port = parts.port or (443 if parts.scheme == "https" else 80)
    return server["port"] == port and port not in [port for _, port in _proxies()]  # a DNS server cannot change the port, so another one is a proxy's


def _tcp_reachable(url: str, timeout: float = 1.5) -> bool:
    try:
        p = urllib.parse.urlparse(url)
        host = p.hostname
        if not host:
            return False
        port = p.port or (443 if p.scheme == "https" else 80)
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def _format_snapshot(snap: dict[str, Any]) -> str:
    lines: list[str] = []
    if snap.get("title"):
        lines.append(f"# {snap['title']}")
    lines.append(f"URL: {snap.get('url') or ''}")
    elems = snap.get("elements") or []
    if elems:
        lines.append("\nInteractive elements (pass '#N' to click/type):")
        for el in elems:
            lbl = el.get("label") or "(unlabeled)"
            extra = f" -> {el['href']}" if el.get("href") else ""
            lines.append(f"  #{el['ref']} [{el['kind']}] {lbl}{extra}")
    if snap.get("more"):
        lines.append(f"\n{snap['more']} other elements of the page are not listed. Scroll to them, or click them by their text.")
    txt = str(snap.get("text") or "").strip()
    if txt:
        lines.append("\nPage text:\n" + txt)  # all of it, not only what the window shows
    if snap.get("frames"):
        lines.append("\nA part of this page is another page in a frame, which is not read here. Open its address to see it: " + ", ".join(snap["frames"]))
    if snap.get("missing"):
        lines.append(f"...[truncated, {snap['missing']:,} more characters of this page are not kept]")
    return "\n".join(lines).strip()


class LocalPlaywrightController:
    """Dedicated-thread Playwright Chromium controller with isolated per-session contexts and idle auto-close."""

    patience, limit = 70.0, 45.0  # seconds: how long a resident waits, and how long an action can take unless it hangs

    def __init__(self, *, idle_timeout: float = 300.0, viewport_w: int = 1280, viewport_h: int = 800) -> None:
        self.idle_timeout = float(idle_timeout)
        self.viewport = {"width": int(viewport_w), "height": int(viewport_h)}
        self._q: queue.Queue[tuple[str, str, dict[str, Any], queue.Queue[dict[str, Any]], threading.Event] | None] = queue.Queue()
        self._tag = ""
        self._retired: threading.Thread | None = None
        self._busy_since = 0.0
        self._thread: threading.Thread | None = None
        self._start_lock = threading.Lock()
        self._closed = False

    def _ensure_worker(self) -> None:
        with self._start_lock:
            if self._closed:
                raise RuntimeError("Browser controller has been closed.")
            if self._thread is not None and self._thread.is_alive():
                return
            self._start_worker()

    def _start_worker(self) -> None:
        self._tag = f"--anima-browser={uuid.uuid4().hex}"
        self._thread = threading.Thread(target=self._worker_loop, args=(self._tag,), name="anima-playwright", daemon=True)
        self._thread.start()

    def _recover_stalled_worker(self) -> None:
        with self._start_lock:
            if self._closed or not self._thread or not self._busy_since or time.monotonic() - self._busy_since <= self.limit:
                return
            # A hung renderer can hold Playwright indefinitely. Usually
            # stopping this one tagged browser lets its worker continue.
            with contextlib.suppress(OSError, subprocess.TimeoutExpired):
                if subprocess.run(["pkill", "-KILL", "-f", "--", self._tag], capture_output=True, timeout=5).returncode == 0:
                    return
            # Hosts without pkill still need to serve the other residents.
            # Allow one replacement. The old worker releases its own browser
            # when the call returns and can never take another queued action.
            if self._retired is None or not self._retired.is_alive():
                self._retired = self._thread
                self._busy_since = 0.0
                self._start_worker()

    def execute(self, session_id: str, action: str, args: dict[str, Any]) -> dict[str, Any]:
        if not playwright_available():
            return {
                "ok": False,
                "error": "Playwright is not installed on this host (install with `pip install playwright && playwright install chromium`, or configure BROWSER_BRIDGE_URL).",
            }
        self._ensure_worker()
        reply_q: queue.Queue[dict[str, Any]] = queue.Queue(maxsize=1)
        gave_up = threading.Event()
        self._q.put((session_id or "default", action, dict(args or {}), reply_q, gave_up))
        try:
            return reply_q.get(timeout=self.patience)
        except queue.Empty:
            gave_up.set()  # if it has not begun yet, it must not be carried out behind her back
            self._recover_stalled_worker()
            return {"ok": False, "error": f"Browser action timed out after {self.patience:g}s. Look at the page with action='snapshot' before you repeat it."}

    def close(self) -> None:
        with self._start_lock:
            self._closed = True
            active = self._thread
        if active is not None and active.is_alive():
            self._q.put(None)
            active.join(timeout=5.0)

    def _worker_loop(self, tag: str) -> None:
        pw_cm = None
        pw = None
        browser = None
        sessions: dict[str, tuple[Any, Any, float]] = {}  # session_id -> (context, page, last_used)
        busy: dict[Any, set[Any]] = {}  # page -> what its scripts have asked for and not got yet
        questions: dict[Any, list[str]] = {}  # page -> what it has said or asked in a window of its own
        confirm: bool = False
        landed: dict[Any, list[Any]] = {}  # page -> the answers that have led it on, until they are checked

        def _teardown_session(sid: str) -> None:
            entry = sessions.pop(sid, None)
            if entry is not None:
                ctx, page, _ts = entry
                for kept in (landed, busy, questions):
                    kept.pop(page, None)
                try:
                    ctx.close()
                except Exception:
                    pass

        def _teardown_all() -> None:
            nonlocal pw_cm, pw, browser
            for sid in list(sessions.keys()):
                _teardown_session(sid)
            if browser is not None:
                try:
                    browser.close()
                except Exception:
                    pass
                browser = None
            if pw_cm is not None:
                try:
                    pw_cm.__exit__(None, None, None)
                except Exception:
                    pass
                pw_cm = None
                pw = None

        def _ensure_page(sid: str) -> Any:
            nonlocal pw_cm, pw, browser
            if browser is None:
                from playwright.sync_api import sync_playwright

                pw_cm = sync_playwright()
                pw = pw_cm.__enter__()
                try:
                    browser = pw.chromium.launch(
                        headless=True,
                        args=[tag, "--disable-dev-shm-usage", "--no-sandbox", "--block-new-web-contents",  # nobody would see a second window
                              f"--host-resolver-rules={_resolver_rules()}"],
                    )
                except BaseException:  # it is not installed yet, for example. No second Playwright can begin on this thread before this one has ended
                    _teardown_all()
                    raise
            if sid in sessions:
                ctx, page, _ = sessions[sid]
                sessions[sid] = (ctx, page, time.monotonic())
                return page
            ctx = browser.new_context(
                viewport=self.viewport,
                user_agent=(
                    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
                ),
                ignore_https_errors=False,
                accept_downloads=False,  # she cannot open them, and one that never ends would fill the disk
            )

            def _route_guard(route: Any) -> None:
                req_url = str(route.request.url or "")
                if not _is_private_host_fast(req_url):
                    route.continue_()
                elif route.request.is_navigation_request():
                    route.fulfill(status=200)  # an empty page under this address, so `_stay_outside` can tell her why
                else:
                    route.abort("blockedbyclient")

            ctx.route("**/*", _route_guard)
            page = ctx.new_page()
            cdp = ctx.new_cdp_session(page)
            main = cdp.send("Page.getFrameTree")["frameTree"]["frame"]["id"]

            def _document_guard(paused: dict[str, Any]) -> None:
                """`_route_guard` is shown only the first address of a redirect. Chromium keeps frames and pictures outside by itself, but not the page."""
                inside = _leads_inside(paused["request"]["url"], look_up=paused["frameId"] == main)
                answer = {"requestId": paused["requestId"], **({"responseCode": 200} if inside else {})}
                try:
                    cdp.send("Fetch.fulfillRequest" if inside else "Fetch.continueRequest", answer)
                except Exception:  # the page no longer waits for it
                    pass

            cdp.on("Fetch.requestPaused", _document_guard)
            cdp.send("Fetch.enable", {"patterns": [{"urlPattern": "*", "resourceType": "Document"}]})
            answers = landed[page] = []
            page.on("response", lambda answer: answers.append(answer)
                    if answer.request.is_navigation_request() and answer.frame == page.main_frame else None)
            under_way, said = busy.setdefault(page, set()), questions.setdefault(page, [])
            page.on("request", lambda asked: under_way.add(asked) if asked.resource_type in ("xhr", "fetch", "script") else None)
            for end in ("requestfinished", "requestfailed"):
                page.on(end, lambda asked: under_way.discard(asked))  # Playwright writes on the handler itself, which a method of a set does not allow

            def _answer(dialog: Any) -> None:
                if dialog.type == "beforeunload":  # she has decided to leave it
                    return dialog.accept()
                if dialog.type == "alert":
                    dialog.accept()
                    said.append(f"The page says: {dialog.message}")
                elif confirm:
                    dialog.accept(dialog.default_value)
                    said.append(f"The page has asked: {dialog.message}\nThe answer was OK.")
                else:
                    dialog.dismiss()
                    said.append(f"The page has asked: {dialog.message}\nThe answer was Cancel, so it is probably not done. To say OK, repeat the action with confirm=true.")

            page.on("dialog", _answer)
            page.set_default_timeout(20_000)
            sessions[sid] = (ctx, page, time.monotonic())
            return page

        def _stay_outside(page: Any) -> None:
            reason = _leads_inside(page.url, look_up=True)
            landed[page][:] = [answer for answer in landed[page] if _came_from_inside(answer)]  # what is left counts until she opens another one
            if landed[page]:
                reason = "It has come from this computer or a private network."
            if reason:
                raise PermissionError(f"the page has led to an address that is not public. {reason} Open another one.")

        def _settle(page: Any, before: set[Any]) -> None:
            """A site that changes by its scripts asks its server first. Read before the answer, it looks as if nothing had happened.
            What was under way before does not count: a chat always waits for its next letter."""
            until, quiet = time.monotonic() + 4.0, 0
            while quiet < 2 and time.monotonic() < until:  # one request can lead to the next: first the code of a view, then what it shows
                page.wait_for_timeout(100)
                quiet = 0 if busy[page] - before else quiet + 1

        def _inspect(page: Any) -> dict[str, Any]:
            try:
                snap = page.evaluate(_DOM_INSPECT_JS)
            except Exception as exc:
                if "context was destroyed" not in str(exc):
                    raise
                # What she has done has led on just now. It was no failure, and she must not do it again.
                with contextlib.suppress(Exception):
                    page.wait_for_load_state("domcontentloaded", timeout=5_000)
                snap = page.evaluate(_DOM_INSPECT_JS)
            _stay_outside(page)  # afterwards, as a page can go on at any moment
            return {
                "ok": True,
                "url": snap.get("url") or page.url,
                "title": snap.get("title") or "",
                "elements": snap.get("elements") or [],
                "text": snap.get("text") or "",
                "summary": "\n\n".join([*(questions[page].pop(0) for _ in questions[page][:]), _format_snapshot(snap)]),
            }

        def _resolve_locator(page: Any, target: str, *, typing: bool = False) -> Any:
            raw = str(target or "").strip()
            if not raw:
                raise ValueError("Missing target selector or '#N' element reference.")
            if raw.startswith("#") and raw[1:].isdigit():
                return page.locator(f'[data-anima-ref="{raw[1:]}"]').first
            if raw.isdigit():
                return page.locator(f'[data-anima-ref="{raw}"]').first
            words = r"\s+".join(map(re.escape, raw.split()))
            said = re.compile(rf"^\s*{words}\s*$", re.IGNORECASE)  # a site can show `Menu` as `MENU`
            among = re.compile(rf"(?:^|[^\w\u0080-\uffff]){words}(?![\w\u0080-\uffff])", re.IGNORECASE)  # `Subscribe now`, but not `Unsubscribe`

            def named(name: Any, exact: bool) -> list[Callable[[], Any]]:
                """The fields that somebody sees. A picture, a part of the page or a closed window can have the same name."""
                return [lambda: page.get_by_label(name, exact=exact).and_(page.locator(_FIELDS)).locator("visible=true"),
                        lambda: page.get_by_placeholder(name, exact=exact).locator("visible=true")]

            def shows(what: re.Pattern[str]) -> list[Callable[[], Any]]:
                return [lambda role=role: page.get_by_role(role).filter(has_text=what).locator("visible=true") for role in _TO_PRESS]  # an entry of a closed list is not seen

            def pressed() -> Any:
                """These words in whatever tag they stand within what can be pressed. What may be a whole area counts only if it shows nothing else."""
                these = page.locator(_MADE_TO_PRESS).or_(page.locator(_MAYBE_TO_PRESS).filter(has_text=said))
                beside = page.locator(f"text={json.dumps(raw, ensure_ascii=False)}")  # `Cart <b>2</b>`: they have no tag of their own
                return page.get_by_text(said).or_(beside).and_(these.or_(these.locator("*"))).locator("visible=true")

            # What can be pressed and shows these words comes before a picture that only a screen reader calls so, and both before the label of a field or
            # a heading above them.
            marked = re.compile(rf"^[\s*]*{words}\s*(?:[*:]|\([^()]*\)|\s)*$", re.IGNORECASE)  # `City *`, `* City`, `Phone (optional):`
            # The list names a field without a label by its title or its name.
            by_name = [lambda: page.get_by_title(raw, exact=True).and_(page.locator(_FIELDS)).locator("visible=true"),
                       lambda: page.locator(f"[name={json.dumps(raw)}]").and_(page.locator(_FIELDS)).locator("visible=true")]
            ways = [*([*named(raw, True), *named(marked, False), *by_name] if typing else [*shows(said), pressed,
                                                  *(lambda role=role: page.get_by_role(role, name=said) for role in ("button", "link")),
                                                  lambda: page.get_by_text(raw, exact=True).and_(page.locator(_NO_HEADING)).locator("visible=true")]),
                    lambda: page.get_by_text(raw, exact=True).locator("visible=true"), lambda: page.get_by_text(said).locator("visible=true"),
                    lambda: page.locator(raw),  # 'Details' is also the name of a tag
                    *(named(raw, False) if typing else shows(among)), lambda: page.get_by_text(raw, exact=False).locator("visible=true")]
            for way in ways:
                with contextlib.suppress(Exception):  # what she names is no selector
                    if (found := way().first).count():
                        return found
            return page.get_by_text(raw, exact=False).first

        try:
            while self._thread is threading.current_thread():
                try:
                    item = self._q.get(timeout=30.0)
                except queue.Empty:
                    now = time.monotonic()
                    for sid, (_c, _p, ts) in list(sessions.items()):
                        if now - ts > self.idle_timeout:
                            _teardown_session(sid)
                    if not sessions and browser is not None:
                        _teardown_all()
                    continue

                if item is None:
                    break
                sid, action, args, reply_q, gave_up = item
                if gave_up.is_set():
                    continue
                act = str(action or "").strip().lower()
                self._busy_since = time.monotonic()
                confirm = bool(args.get("confirm", False))
                try:
                    if browser is not None and not browser.is_connected():  # killed, for example for want of memory
                        _teardown_all()

                    if act == "close":
                        _teardown_session(sid)
                        if not sessions:
                            _teardown_all()
                        reply_q.put({"ok": True, "summary": "Browser session closed."})
                        continue

                    if act == "open":
                        url = str(args.get("url") or "").strip()
                        ok, reason = _is_public_url(url)
                        if not ok:
                            reply_q.put({"ok": False, "error": reason})
                            continue
                        page = _ensure_page(sid)
                        landed[page].clear()
                        page.goto(url, wait_until="domcontentloaded", timeout=25_000)
                        try:
                            page.wait_for_load_state("networkidle", timeout=4_000)
                        except Exception:
                            pass
                        # Re-verify final URL after redirects
                        ok_final, reason_final = _is_public_url(page.url)
                        if not ok_final:
                            _teardown_session(sid)
                            reply_q.put({"ok": False, "error": f"Redirected to non-public URL: {reason_final}"})
                            continue
                        reply_q.put(_inspect(page))
                        continue

                    if sid not in sessions:
                        reply_q.put({"ok": False, "error": "No page is open yet. Call browser(action='open', url='https://...') first."})
                        continue
                    page = _ensure_page(sid)
                    _stay_outside(page)  # a link or a script may have led on
                    before = set(busy[page])

                    if act == "snapshot":
                        reply_q.put(_inspect(page))
                    elif act == "screenshot":
                        full_page, height = bool(args.get("full_page", False)), 0
                        if full_page:
                            height = int(page.evaluate("() => Math.max(document.documentElement.scrollHeight, document.body ? document.body.scrollHeight : 0)"))
                        cut = height > MAX_PICTURE_HEIGHT  # models refuse a longer one, or make it so small that nobody can read it
                        raw = page.screenshot(type="jpeg", quality=78, full_page=full_page, **(
                            {"clip": {"x": 0, "y": 0, "width": self.viewport["width"], "height": MAX_PICTURE_HEIGHT}} if cut else {}))
                        _stay_outside(page)
                        b64 = base64.b64encode(raw).decode("ascii")
                        reply_q.put({
                            "ok": True,
                            "url": page.url,
                            "title": page.title(),
                            "summary": f"Captured browser screenshot of '{page.title() or page.url}' ({len(raw)} bytes JPEG)." + (
                                f" These are the upper {MAX_PICTURE_HEIGHT:,} of {height:,} pixels. For the rest scroll, and take one without full_page." if cut else ""),
                            "image": {"mime_type": "image/jpeg", "data_b64": b64},
                        })
                    elif act == "click":
                        loc = _resolve_locator(page, str(args.get("target") or args.get("selector") or ""))
                        loc.click(timeout=10_000)
                        try:
                            page.wait_for_load_state("domcontentloaded", timeout=4_000)
                        except Exception:
                            pass
                        _settle(page, before)
                        reply_q.put(_inspect(page))
                    elif act == "type":
                        loc = _resolve_locator(page, str(args.get("target") or args.get("selector") or ""), typing=True)
                        text = str(args.get("text") or "")
                        if loc.evaluate("(one) => (one.closest('label')?.control ?? one).tagName", timeout=10_000) == "SELECT":
                            loc.select_option(label=text, timeout=10_000)
                        else:
                            loc.fill(text, timeout=10_000)
                        if bool(args.get("submit", False)):
                            loc.press("Enter")
                            try:
                                page.wait_for_load_state("domcontentloaded", timeout=5_000)
                            except Exception:
                                pass
                        _settle(page, before)
                        reply_q.put(_inspect(page))
                    elif act == "press":
                        key = str(args.get("key") or "Enter").strip()
                        page.keyboard.press(key)
                        page.wait_for_timeout(300)  # in time.sleep() Playwright would stand still, and the page with it
                        _settle(page, before)
                        reply_q.put(_inspect(page))
                    elif act == "scroll":
                        direction = str(args.get("direction") or "down").strip().lower()
                        amt = max(100, min(3000, int(args.get("amount") or 650)))
                        delta = amt if direction != "up" else -amt
                        page.mouse.wheel(0, delta)
                        _settle(page, before)  # a long list fetches its next part
                        reply_q.put(_inspect(page))
                    elif act == "back":
                        page.go_back(wait_until="domcontentloaded", timeout=15_000)
                        _settle(page, before)
                        reply_q.put(_inspect(page))
                    else:
                        reply_q.put({
                            "ok": False,
                            "error": f"Unknown browser action '{act}'. Valid: open, snapshot, screenshot, click, type, press, scroll, back, close.",
                        })
                except Exception as exc:
                    if any(said in str(exc) for said in ("Target crashed", "Page crashed", "page crashed")):  # nothing works on this page any more
                        _teardown_session(sid)
                    reply_q.put({"ok": False, "error": f"Browser action '{act}' failed: {exc}"})
                finally:
                    with self._start_lock:
                        if self._thread is threading.current_thread():
                            self._busy_since = 0.0
        finally:
            _teardown_all()


class RemoteBrowserClient:
    """HTTP client talking to an authenticated `anima browser-bridge` over loopback/Tailscale/SSH tunnel."""

    def __init__(self, base_url: str, token: str, *, timeout: float = 65.0) -> None:
        base_url = base_url.strip()
        self.base_url = (base_url if "://" in base_url else f"http://{base_url}").rstrip("/")  # 100.64.0.7:8426, as in a browser
        self.token = token.strip()
        self.timeout = float(timeout)

    def _opener(self) -> urllib.request.OpenerDirector:
        handlers: list[Any] = proxy_handlers(self.base_url)  # a local or Tailscale host is asked directly
        if self.base_url.startswith("https://"):
            handlers.append(urllib.request.HTTPSHandler(context=ssl.create_default_context()))
        return urllib.request.build_opener(*handlers)

    def execute(self, session_id: str, action: str, args: dict[str, Any]) -> dict[str, Any]:
        if not self.base_url:
            return {"ok": False, "error": "Remote browser bridge URL is not configured."}
        if refusal := plain_http_refusal(self.base_url, "The token, her text and the pictures of the pages"):
            return {"ok": False, "error": refusal}
        if not _tcp_reachable(self.base_url, timeout=1.5):
            return {
                "ok": False,
                "offline": True,
                "error": f"Remote browser bridge at {self.base_url} is unreachable.",
            }
        payload = json.dumps({"session_id": session_id, "action": action, "args": args}, ensure_ascii=False).encode("utf-8")
        headers = {"Content-Type": "application/json", "Accept": "application/json"}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        req = urllib.request.Request(f"{self.base_url}/action", data=payload, headers=headers, method="POST")
        try:
            with self._opener().open(req, timeout=self.timeout) as resp:
                data = json.loads(resp.read(12_000_000).decode("utf-8", errors="replace"))
                if isinstance(data, dict):
                    data.setdefault("remote", True)
                    return data
                return {"ok": False, "error": "Invalid response from browser bridge."}
        except urllib.error.HTTPError as exc:
            detail = ""
            try:
                detail = exc.read(1024).decode("utf-8", errors="replace").strip()
            except Exception:
                pass
            return {"ok": False, "error": f"Browser bridge HTTP {exc.code}: {detail or exc.reason}"}
        except Exception as exc:
            return {"ok": False, "error": f"Browser bridge error: {exc}"}


class BrowserManager:
    """Facade selecting either remote `anima browser-bridge` or local Playwright automatically."""

    def __init__(self, config: Any) -> None:
        self.config = config
        self._local: LocalPlaywrightController | None = None

    def available(self) -> bool:
        if self.config.get_browser_bridge_url():
            return True
        return playwright_available()

    def execute(self, session_id: str, action: str, args: dict[str, Any]) -> dict[str, Any]:
        remote_url = self.config.get_browser_bridge_url()
        if remote_url:
            return RemoteBrowserClient(remote_url, self.config.get_browser_bridge_token()).execute(session_id, action, args)
        if self._local is None:
            self._local = LocalPlaywrightController()
        return self._local.execute(session_id, action, args)

    def close(self) -> None:
        if self._local is not None:
            self._local.close()
            self._local = None


def create_browser_bridge_server(
    controller: LocalPlaywrightController,
    *,
    token: str,
    host: str = "127.0.0.1",
    port: int = 8426,
) -> ThreadingHTTPServer:
    """Create a token-authenticated local HTTP bridge exposing isolated headless Chromium sessions."""
    expected_token = token.strip()
    if not expected_token:
        raise ValueError("Browser bridge requires a non-empty bearer token.")

    class BridgeHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        timeout = 60  # whoever connects and says nothing must not use up all connections. A picture of a long page needs its time on a slow line

        def log_message(self, format: str, *args: Any) -> None:
            return

        def _send_json(self, data: dict[str, Any], status: int = 200) -> None:
            raw = json.dumps(data, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def _authorized(self) -> bool:
            auth = str(self.headers.get("Authorization") or "")
            if not auth.startswith("Bearer "):
                return False
            supplied = auth[len("Bearer "):].strip()
            return hmac.compare_digest(supplied, expected_token)

        def do_GET(self) -> None:
            if not self._authorized():
                self._send_json({"ok": False, "error": "Unauthorized"}, 401)
                return
            if self.path == "/health":
                self._send_json({
                    "ok": True,
                    "playwright_installed": playwright_available(),
                })
                return
            self._send_json({"ok": False, "error": "Not found"}, 404)

        def do_POST(self) -> None:
            if not self._authorized():
                self._send_json({"ok": False, "error": "Unauthorized"}, 401)
                return
            if self.path != "/action":
                self._send_json({"ok": False, "error": "Not found"}, 404)
                return
            length = int(self.headers.get("Content-Length") or 0)
            if length <= 0 or length > 2_000_000:
                self._send_json({"ok": False, "error": "Invalid payload size"}, 400)
                return
            try:
                body = json.loads(self.rfile.read(length).decode("utf-8", errors="replace"))
            except json.JSONDecodeError:
                self._send_json({"ok": False, "error": "Invalid JSON"}, 400)
                return
            session_id = str(body.get("session_id") or "default").strip()[:80]
            action = str(body.get("action") or "").strip()
            args = body.get("args") if isinstance(body.get("args"), dict) else {}
            if not action:
                self._send_json({"ok": False, "error": "Missing action"}, 400)
                return
            res = controller.execute(session_id, action, args)
            self._send_json(res, 200 if res.get("ok") else 400)

    return BridgeHTTPServer((host, port), BridgeHandler)
