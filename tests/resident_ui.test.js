// Run with Node and Playwright installed: node --test tests/resident_ui.test.js
const { test } = require("node:test");
const path = require("node:path");
const { chromium } = require("playwright");

async function checkUI(page, base) {
  const people = [{ id: "primary", name: "Mica", model: "openai:mica" },
    { id: "nora", name: "Nora", model: "openai:nora" }];
  const modelChanges = [];
  const residentActions = [];
  const settings = { life_partner_mode: true, morning_briefing_time: "08:30",
    calendar_ics_urls: ["https://example.org/a,b.ics"], connectors: { email_configured: false } };
  const saves = [];
  const mail = { id: 42, being_id: "nora", action_type: "send_email", summary: "Letter",
    payload: { from: "owner@example.org", to: "test@example.org", subject: "Hello", body: "Test email" } };
  const sent = [];
  let rejectNext = false;
  let approvals = [mail], queue = [];
  const decisions = [];
  let triageEnabled = false;
  const checks = [{ skipped: "web_disabled" }, { warnings: ["Partial calendar"] },
    { last_poll: { warnings: ["Inbox unavailable"] } }, { last_error: "Read failed" }, {}];
  let letters = null;
  const added = [];
  let finishSlow;
  let release;
  const delayed = new Promise((resolve) => { release = resolve; });
  let first = true;
  await page.route(base + "/api/**", async route => {
    const request = route.request();
    const url = request.url().slice(base.length);
    let json = {};
    if (url === "/api/state") json = { beings: people, pending_approvals: approvals, ...settings };
    if (url === "/api/settings") {
      const fields = request.postDataJSON();
      saves.push(fields);
      Object.assign(settings, fields);
    }
    if (url.startsWith("/api/approvals/")) {
      decisions.push(url);
      approvals = queue;
      if (url.endsWith("/44/reject")) {
        return route.fulfill({ status: 400, json: { error: "Already decided" } });
      }
    }
    if (["/api/mcp", "/api/peers", "/api/monitors"].includes(url)) {
      const entry = request.postDataJSON();
      added.push([url, entry.name]);
      if (entry.name === "slow") await new Promise((resolve) => { finishSlow = resolve; });
      json = { ok: true, server: entry, peer: entry, monitor: entry, sync: { ok: true, tools_count: 2 } };
    }
    if (url === "/api/monitors/5/check") json = { ok: true, state: checks.shift() };
    if (url === "/api/monitors/5/toggle") triageEnabled = request.postDataJSON().enabled;
    if (url === "/api/message") {
      const cmd = request.postDataJSON().text;
      if (cmd === "/approve 42") return route.fulfill({ status: 400, json: {
        ok: false, command: "/approve", status: "delivery_unknown",
        reply: "Delivery unconfirmed. Verify the sent mailbox before retrying.",
      } });
      if (cmd === "/reject abc") return route.fulfill({ status: 400, json: {
        ok: false, command: "/reject", reply: "Invalid approval ID.",
      } });
      if (rejectNext) {
        rejectNext = false;
        return route.fulfill({ status: 413, json: { error: "Request too large" } });
      }
      sent.push(request.postDataJSON());
    }
    if (["/api/wake", "/api/dream", "/api/train-lora", "/api/export-lora", "/api/briefing"].includes(url)) {
      residentActions.push([url, request.postDataJSON().being_id]);
    }
    if (url === "/api/models") json = { local: [], cloud: [], chatgpt: { pending: { state: "waiting", url: "https://example.org/?" + "x".repeat(500) } }, auth_required: [{ hint: "Unsloth needs a key" }] };
    if (url === "/api/model") {
      const change = request.postDataJSON();
      modelChanges.push(change);
      people.find(b => b.id === change.being_id).model = change.model;
      json = change;
    }
    if (url.startsWith("/api/activity?being=")) {
      const id = url.split("=")[1];
      const background_tasks = Array.from({ length: 10 }, (_, i) => ({
        id: 10 - i, status: i === 9 ? "queued" : "running", goal: "Work " + (10 - i), steps: 0, max_steps: 3,
      }));
      const signal = { category: "meeting_prep", severity: "urgent", title: "Lunch" };
      json = { being_id: id, background_tasks, beings: people,
        email_triage: { enabled: true, configured: true, owner: triageEnabled ? "nora" : "primary" },
        recent_deliveries: [{ id: 33, action_type: "send_email", status: "sending", result: "Please wait" },
          ...[25, 24, 23, 22, 21, 20].map((n) => ({ id: n, action_type: "send_email", status: "executed", result: "Sent" }))],
        recent_approvals: [{ id: 34, action_type: "register_mcp", status: "executed", result: "2 tools" },
          { id: 33, action_type: "send_email", status: "sending", result: "Please wait" }],
        life_signals: [signal, { ...signal, consumed_at: "today", episode_id: 2 },
          { ...signal, consumed_at: "today", episode_id: null }], monitors: id === "nora" ? [
        { id: 5, name: "Invoices", kind: "email_triage", enabled: triageEnabled, interval_minutes: 15 },
      ] : [], recent_episodes: [{ id: 1, summary: "activity-" + id }] };
    }
    if (url.startsWith("/api/beings/")) {
      const being = people.find(b => url.endsWith("/" + b.id));
      if (first && being.id === "nora") {
        first = false;
        await delayed;
      }
      json = { being, messages: letters || [{ sender_type: "being", content: "letter-" + being.id }] };
    }
    await route.fulfill({ json });
  });
  await page.addInitScript(() => {
    window.EventSource = class extends EventTarget {
      constructor() { super(); this.names = []; window.live = this; }
      addEventListener(name, ...rest) { this.names.push(name); super.addEventListener(name, ...rest); }
    };
  });
  const errors = [];
  const check = (condition, name) => { if (!condition) errors.push(name); };
  const select = name => page.locator(".being-item", { hasText: name }).click();
  const title = page.locator("#being-name");
  await page.goto(base + "/");
  await page.waitForFunction(() => document.querySelector("#being-name").textContent === "Mica");
  await page.waitForFunction(() => window.live);
  check(await page.evaluate(() => ["approval_requested", "approval_sending", "approval_decided", "settings_updated", "home_status",
    "life_signal"].every((name) => window.live.names.includes(name))), "the page misses news of the home");
  check(await page.getAttribute("#chat-image-input", "accept") === "image/jpeg,image/png,image/webp", "unreadable images offered");
  const banner = page.locator("#approval-banner");
  check((await banner.textContent()).includes("Nora"), "requester missing");
  check((await banner.textContent()).includes("owner@example.org"), "sender missing");
  async function refreshBanner() {
    const loaded = page.waitForResponse(base + "/api/beings/primary");
    await page.evaluate(() => document.getElementById("btn-pause").click());
    await (await loaded).finished();
  }
  const firstButton = await page.waitForSelector("#btn-app-approve");
  await firstButton.focus();
  approvals = [{ ...mail, id: 43 }, mail];
  await refreshBanner();
  check(await firstButton.getAttribute("data-id") === "42", "approval changed during focus");
  approvals = [{ ...mail, id: 43 }];
  await refreshBanner();
  check(!(await firstButton.evaluate(b => b.isConnected)), "approval button reused for a different action");
  await page.keyboard.press("Space");
  await page.click("#btn-app-reject");
  await page.waitForFunction(() => document.querySelector("#approval-banner").hidden);
  check(!await banner.isVisible(), "stale approval visible");
  check(decisions.length === 1 && decisions[0] === "/api/approvals/43/reject", "wrong approval executed");
  check(!await page.locator("#cu-banner").isVisible(), "stale computer access visible");
  check(!(await banner.textContent()).includes("Test email"), "stale approval body");
  check(!await page.getAttribute("#btn-app-approve", "data-id"), "stale approval ID");

  const panel = await page.textContent("#panel-activity");
  for (const caption of ["#33 [send_email] · sending", "#34 [register_mcp] · executed", "#20 [send_email] · executed", "Pending · urgent", "Delivered · urgent", "Withdrawn · urgent"]) {
    check(panel.includes(caption), "missing delivery state " + caption);
  }
  check(panel.split("#33 [send_email]").length === 2, "delivery listed twice");
  // The creator sees everything that an approval of an MCP server allows.
  approvals = [{ id: 45, being_id: "nora", action_type: "register_mcp", summary: "Notes", payload: { name: "notes",
    transport: "http", url: "http://127.0.0.1:9/mcp", env_keys: ["NOTES_KEY"], headers: { "X-Key": "NOTES_KEY" }, allow_private: true } }];
  await refreshBanner();
  for (const part of ["http://127.0.0.1:9/mcp", "allow_private=true", "Env keys: NOTES_KEY", "X-Key<-$NOTES_KEY"]) {
    check((await banner.textContent()).includes(part), "approval hides " + part);
  }
  approvals = [{ ...mail, id: 44 }];
  await page.evaluate(() => document.dispatchEvent(new Event("visibilitychange")));
  await page.waitForFunction(() => document.querySelector("#btn-app-reject").dataset.id === "44");
  await page.click("#btn-app-reject");
  await page.waitForFunction(() => document.querySelector("#approval-banner").hidden);
  check(decisions[1] === "/api/approvals/44/reject", "stale decision not refreshed");
  // The second half of a double click must not decide a request that has just taken the place of the first.
  queue = [{ ...mail, id: 47 }];
  approvals = [{ ...mail, id: 46 }];
  await page.evaluate(() => document.dispatchEvent(new Event("visibilitychange")));
  await page.waitForFunction(() => document.querySelector("#btn-app-reject").dataset.id === "46");
  await page.dblclick("#btn-app-reject", { delay: 150 });
  await page.waitForFunction(() => document.querySelector("#btn-app-reject").dataset.id === "47");
  check(decisions.length === 3 && decisions[2] === "/api/approvals/46/reject", "double click decided an unread request");
  approvals = queue = [];
  await refreshBanner();

  const input = page.locator("#chat-input");
  await input.fill("Only for Mica");
  const started = page.waitForRequest(base + "/api/beings/nora");
  await select("Nora");
  await started;
  check(await page.isDisabled("#btn-send"), "send enabled during switch");
  const controls = ["#btn-wake", "#btn-quick-briefing", "#btn-dream", "#btn-train-lora", "#btn-lora", "#btn-slash-trigger", "#btn-add-monitor"];
  const briefing = page.locator("#panel-activity button").filter({ hasText: /Briefing|брифінг/ });
  for (const selector of controls) {
    check(await page.isDisabled(selector), selector + " enabled during switch");
  }
  check(await briefing.isDisabled(), "briefing enabled during switch");
  check(await page.isDisabled("#open-model-modal"), "model selector enabled during switch");
  await page.evaluate(() => document.getElementById("open-model-modal").click());
  check(!await page.locator("#model-dialog").isVisible(), "stale model dialog opened");
  if (errors.length) throw Error(errors.join(", "));
  const loaded = page.waitForResponse(base + "/api/beings/primary");
  await select("Mica");
  await loaded;
  const late = page.waitForResponse(base + "/api/beings/nora");
  release();
  await (await late).finished();
  await page.waitForFunction(() => !document.querySelector("#btn-send").disabled);
  await page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))));
  check(await title.textContent() === "Mica", "stale title");
  check((await page.textContent("#chat-feed")).includes("letter-primary"), "stale letters");
  check((await page.textContent("#panel-activity")).includes("activity-primary"), "stale activity");
  await select("Nora");
  await page.waitForFunction(() => document.querySelector("#being-name").textContent === "Nora");
  check(await input.inputValue() === "", "draft crossed chats");
  for (const selector of controls) check(await page.isEnabled(selector), selector + " stuck after switch");
  check(await briefing.isEnabled(), "briefing stuck after switch");
  const wake = page.waitForResponse(base + "/api/wake");
  await page.evaluate(() => document.getElementById("btn-wake").click());
  await wake;
  check(residentActions.length === 1 && residentActions[0][1] === "nora", "wake targeted the wrong resident");
  const briefed = page.waitForResponse(base + "/api/briefing");
  await page.evaluate(() => document.getElementById("btn-quick-briefing").click());
  await briefed;
  check(residentActions[1].join() === "/api/briefing,nora", "briefing targeted the wrong resident");
  const pendingJob = page.locator("#panel-activity .act-item").filter({ hasText: "#1 queued" });
  check(await pendingJob.locator("button").count() === 1, "old queued job cannot be cancelled");
  const cancelled = page.waitForResponse(base + "/api/tasks/1/cancel");
  await pendingJob.locator("button").evaluate(button => button.click());
  await cancelled;
  const recipient = page.locator("#panel-activity .triage-route");
  check((await recipient.innerText()).includes("Mica (primary)"), "wrong default triage recipient");
  const toggled = page.waitForResponse(base + "/api/monitors/5/toggle");
  await page.evaluate(() => document.querySelector("[data-triage-id='5']").click());
  await toggled;
  await page.waitForFunction(() => document.querySelector("[data-triage-id='5']")?.dataset.enabled === "true");
  check(triageEnabled, "creator cannot reauthorize mail routing");
  check((await recipient.innerText()).includes("Nora (nora)"), "stale mail routing");
  check((await page.locator("[data-triage-id='5']").innerText()).includes("Disable this email monitor"),
    "monitor action promises to stop all mail");
  for (const expected of ["Web access is off", "Partial calendar", "Inbox unavailable", "Read failed", "Checked"]) {
    await page.evaluate(() => document.querySelector("[data-check-id='5']").click());
    await page.waitForFunction(text => document.querySelector("#toast").textContent.includes(text), expected);
    await page.waitForFunction(() => !document.querySelector("[data-check-id='5']")?.disabled);
  }
  await page.click("#open-model-modal");
  check(await page.inputValue("#custom-model-input") === "openai:nora", "wrong model displayed");
  await page.waitForFunction(() => document.getElementById("model-dialog").textContent.includes("Unsloth needs a key"), null, { timeout: 3000 })
    .catch(() => errors.push("missing key not mentioned"));
  await page.fill("#custom-model-input", "openai:updated");
  const applied = page.waitForResponse(base + "/api/model");
  await page.click("#custom-model-form button[type=submit]");
  await applied;
  await page.waitForFunction(() => document.querySelector("#model-circuit-summary").textContent.includes("openai:updated"));
  check(modelChanges.length === 1 && modelChanges[0].being_id === "nora" && !modelChanges[0].apply_all,
    "model applied to wrong resident");
  await page.click("#close-model-modal");
  await input.fill("Only for Nora\n\n\n\n\n");
  const posted = page.waitForResponse(base + "/api/message");
  await input.press("Enter");
  await posted;
  check(sent.length === 1 && sent[0].being_id === "nora", "wrong recipient");
  await page.waitForFunction(() => document.activeElement === document.getElementById("chat-input"), null, { timeout: 3000 })
    .catch(() => errors.push("cannot go on typing after a letter"));
  check(await input.evaluate((box) => box.offsetHeight) < 50, "letter box stays high");
  await select("Mica");
  await page.waitForFunction(() => document.querySelector("#being-name").textContent === "Mica");
  check(await input.inputValue() === "Only for Mica", "draft not restored");
  // A slow image decode and a failed send must stay with this draft.
  await page.evaluate(() => {
    const read = FileReader.prototype.readAsDataURL;
    FileReader.prototype.readAsDataURL = function(file) {
      window.finishRead = () => read.call(this, file);
      FileReader.prototype.readAsDataURL = read;
    };
    const transfer = new DataTransfer();
    transfer.items.add(new File(["pixels"], "mica.png", { type: "image/png" }));
    const picker = document.querySelector("#chat-image-input");
    picker.files = transfer.files;
    picker.dispatchEvent(new Event("change"));
  });
  check(await page.isDisabled("#btn-send"), "can send draft before its attachment is ready");
  await select("Nora");
  await page.waitForFunction(() => document.querySelector("#being-name").textContent === "Nora");
  await page.evaluate(() => window.finishRead());
  check(await page.isEnabled("#btn-send") && !await page.isVisible("#attach-preview"), "image crossed chats");
  await select("Mica");
  await page.waitForFunction(() => document.querySelector("#being-name").textContent === "Mica"
    && !document.getElementById("btn-send").disabled && document.querySelector("#attach-preview").textContent.includes("mica.png"));
  rejectNext = true;
  await page.click("#btn-send");
  await page.waitForFunction(() => document.querySelector("#toast").textContent === "Request too large");
  check(await input.inputValue() === "Only for Mica" && await page.isVisible("#attach-preview"),
    "failed send erased the draft");
  if (errors.length) throw Error(errors.join(", "));
  const retried = page.waitForResponse(base + "/api/message");
  await page.click("#btn-send");
  await retried;
  await page.waitForFunction(() => document.getElementById("chat-input").value === "");
  check(sent.length === 2 && sent[1].being_id === "primary" && sent[1].images.length === 1 && sent[1].require_all_images,
    "retried draft lost its recipient or attachment");
  await input.fill("/reject abc");
  await page.click("#btn-send");
  await page.waitForFunction(() => document.getElementById("toast").textContent === "Invalid approval ID.");
  check(await input.inputValue() === "/reject abc", "invalid command erased before correction");
  await input.fill("/approve 42");
  await page.click("#btn-send");
  await page.waitForFunction(() => document.getElementById("chat-feed").textContent.includes("Verify the sent mailbox"));
  check(await input.inputValue() === "", "terminal email decision left for resubmission");
  await page.click("#open-model-modal");
  check(await page.inputValue("#custom-model-input") === "openai:mica", "other model changed");
  await page.waitForSelector("#chatgpt-status-text a", { timeout: 3000 }).catch(() => errors.push("sign-in page not linked"));
  check(await page.$eval("#model-dialog", (d) => [d, ...d.querySelectorAll("*")].every((n) => n.scrollWidth <= n.clientWidth + 1 || !n.clientWidth)),
    "the long address of the sign-in page stretches the dialog");
  await page.click("#close-model-modal");
  if (errors.length) throw Error(errors.join(", "));
  await page.click("#btn-settings");
  await page.waitForSelector("#settings-dialog[open]");
  for (const invalid of ["25:30", "0830", ""]) {
    await page.fill("#set-briefing-time", invalid);
    await page.click("#settings-form button[type=submit]");
    check(await page.isVisible("#settings-dialog[open]") && !saves.length, "invalid schedule accepted");
  }
  // A wrong value in a section that is not shown must not block saving without a word.
  await page.click('[data-section="integrations"]');
  await page.click("#settings-form button[type=submit]");
  check(await page.isVisible("#set-briefing-time") && !saves.length, "wrong value not shown");
  check((await page.textContent("#badge-email")).includes("not configured"), "mailbox shown as ready");
  // The other tab saves its privacy setting while this form is open.
  settings.life_partner_mode = false;
  await page.fill("#set-briefing-time", "10:53");
  const saved = page.waitForResponse(base + "/api/settings");
  await page.click("#settings-form button[type=submit]");
  await saved;
  check(saves.length === 1 && Object.keys(saves[0]).join() === "morning_briefing_time", "stale settings submitted");
  check(!settings.life_partner_mode && settings.morning_briefing_time === "10:53", "concurrent edit lost");
  if (errors.length) throw Error(errors.join(", "));

  // A line break of the creator and the numbers of a resident arrive as they were written.
  letters = [{ sender_type: "creator", content: "First line\nSecond line" },
    { sender_type: "being", content: "2. By car\n\nThis is the fast one.\n\n3. By train\n5. On foot\n\n1. One\n1. Two\n  1. Inner\n2. Outer\nOr\n2. Other" },
    { sender_type: "being", content: "2 * 3 * 4 or 2*3*(4), *.tmp and *.log, **Mica**\u043c\u0438 *really* 10**-3 to 10**-6 (https://example.org/Mercury_(planet))." }];
  await page.click('[data-tab="letters"]');
  await page.evaluate(() => document.dispatchEvent(new Event("visibilitychange")));
  await page.waitForFunction(() => document.querySelectorAll("#chat-feed ol").length > 1);
  check(await page.$$eval("#chat-feed ol li", (items) => items.map((item) => item.value).join()) === "2,3,5,1,0,1,2,2", "numbers changed");  // 0: counted by the browser
  check(await page.$eval(".msg.creator .md-body", (n) => n.getClientRects()[0].height > 1.5 * parseFloat(getComputedStyle(n).lineHeight)),
    "line breaks of the creator lost");
  check(await page.$$eval("#chat-feed .md-body", (nodes) => {
    const n = nodes.find((one) => one.textContent.startsWith("2 "));
    return n.textContent + n.querySelector("em").textContent + n.querySelector("a").href;
  }) === "2 * 3 * 4 or 2*3*(4), *.tmp and *.log, Mica\u043c\u0438 really 10**-3 to 10**-6 (https://example.org/Mercury_(planet)).reallyhttps://example.org/Mercury_(planet)",
    "asterisks or a link changed");
  // The command button does not replace a letter that is being written.
  await input.fill("A long letter");
  await page.click("#btn-slash-trigger");
  check(await input.inputValue() === "A long letter", "command button erased the letter");
  await input.fill("");
  await page.click("#btn-slash-trigger");
  check(await input.inputValue() === "/" && await page.isVisible("#slash-menu"), "command button does nothing");
  // Enter completes a command, and never sends a bare "/" as a letter.
  await input.press("Enter");
  check(await input.inputValue() === "/" && sent.every((m) => m.text !== "/"), "a slash was sent as a letter");
  await input.pressSequentially("mon");
  const completed = page.waitForRequest(base + "/api/message");
  await input.press("Enter");
  check((await completed).postDataJSON().text === "/monitors", "unfinished command sent");
  await page.waitForFunction(() => document.getElementById("chat-input").value === "");

  // Enter in the fields of a new entry adds it, and an answer can be read over the dialog.
  const openSettings = async (section) => {
    await page.click("#btn-settings");
    await page.waitForSelector("#settings-dialog[open]");
    if (section) await page.click(`[data-section="${section}"]`);
  };
  Object.assign(settings, { connectors_enabled: false, quiet_hours_start: 22, provider_urls: { splash: "http://127.0.0.1:1/v1", unsloth: "http://127.0.0.1:2/v1" },
    federation_enabled: true, federation_listener: "[Errno 49] Can't assign requested address" });
  saves.length = 0;
  await openSettings("mcp");
  for (const [section, field, path] of [["mcp", "#mcp-name", "/api/mcp"], ["federation", "#peer-name", "/api/peers"],
    ["monitors", "#mon-name", "/api/monitors"]]) {
    await page.click(`[data-section="${section}"]`);
    await page.fill(field, "new-" + section);
    await page.press(field, "Enter");
    await page.waitForFunction((id) => document.querySelector(id).value === "", field);
    check(added.at(-1).join() === `${path},new-${section}`, "Enter did not add " + section);
    if (section === "mcp") {
      check((await page.textContent("#toast")).includes("Connectors are off") && await page.isVisible("#mcp-connectors-off"),
        "a server that nobody can use looks connected");
    }
  }
  check(await page.evaluate(() => {
    const toast = document.getElementById("toast"), box = toast.getBoundingClientRect();
    toast.style.pointerEvents = "auto";  // clicks go through it, and so would this question
    return document.elementFromPoint(box.x + box.width / 2, box.y + box.height / 2)?.id === "toast";
  }), "message hidden behind the dialog");
  check((await page.textContent("#settings-monitors-title")).includes("Mica (primary)"), "monitors of an unnamed resident");
  check((await page.textContent("#settings-triage-route")).includes("Nora (nora)"), "mail recipient not named");
  await page.click('[data-section="federation"]');
  check((await page.textContent("#badge-federation")).includes("Can't assign"), "closed port shown as active");
  // While one server is still starting, the next one can be typed in and is not lost.
  await page.click('[data-section="mcp"]');
  await page.fill("#mcp-name", "slow");
  const slow = page.waitForRequest(base + "/api/mcp");
  await page.click("#btn-add-mcp");
  await slow;
  await page.fill("#mcp-name", "next");
  await page.click("#settings-form button[type=submit]");
  check(await page.isVisible("#mcp-name") && !saves.length, "second entry dropped by Save");
  finishSlow();
  await page.waitForFunction(() => document.getElementById("toast").textContent.includes("slow"));
  check(await page.inputValue("#mcp-name") === "next", "second entry erased by the first");
  // What is not shown does not count as an unfinished entry.
  await page.fill("#mcp-name", "");
  await page.fill("#mcp-command", "npx");
  await page.selectOption("#mcp-transport", "http");
  await page.click('[data-section="general"]');
  await page.click("#settings-form button[type=submit]");
  await page.waitForFunction(() => !document.getElementById("settings-dialog").open, null, { timeout: 3000 })
    .catch(() => errors.push("hidden fields block Save"));
  saves.length = 0;
  await openSettings("federation");
  // An entry that was not added is not silently dropped by Save.
  await page.fill("#peer-url", "http://100.64.0.2:8427");
  await page.click("#settings-form button[type=submit]");
  check(await page.isVisible("#peer-url") && !saves.length, "unfinished entry dropped");
  await page.fill("#peer-url", "");
  // Only what was changed is posted: one of two addresses, one calendar per line, no empty hour as midnight.
  await page.click('[data-section="integrations"]');
  await page.fill("#set-cal-urls", "https://example.org/a,b.ics\nhttps://example.org/c.ics");
  await page.fill("#set-github-token", "secret");
  await page.click('[data-section="models"]');
  await page.fill("#set-splash-url", "http://127.0.0.1:3/v1");
  await page.click('[data-section="general"]');
  await page.fill("#set-quiet-start", "");
  const partly = page.waitForResponse(base + "/api/settings");
  await page.click("#settings-form button[type=submit]");
  await partly;
  const reloaded = await page.waitForResponse(base + "/api/state");
  check(JSON.stringify(saves[0]) === JSON.stringify({ provider_urls: { splash: "http://127.0.0.1:3/v1" }, github_token: "secret",
    calendar_ics_urls: ["https://example.org/a,b.ics", "https://example.org/c.ics"] }), "wrong settings posted " + JSON.stringify(saves[0]));
  await reloaded.finished();
  await page.waitForFunction(() => !document.getElementById("settings-dialog").open);
  settings.morning_briefing_time = "07:15";  // changed elsewhere
  await openSettings("integrations");
  check(await page.inputValue("#set-github-token") === "" && await page.inputValue("#set-briefing-time") === "07:15",
    "settings opened with old values");
  // Selecting text with the mouse may end outside of the dialog.
  const field = await (await page.$("#set-cal-cli")).boundingBox();
  await page.mouse.move(field.x + 20, field.y + 10);
  await page.mouse.down();
  await page.mouse.move(5, 5);
  await page.mouse.up();
  check(await page.isVisible("#settings-dialog[open]"), "settings closed while selecting text");
  // On a phone nothing is cut off, and everything has a translation.
  await page.setViewportSize({ width: 375, height: 667 });
  const cut = () => page.evaluate(() => {
    const dialog = document.getElementById("settings-dialog").getBoundingClientRect();
    const save = document.querySelector("#settings-form button[type=submit]").getBoundingClientRect();
    return save.bottom > dialog.bottom || save.right > dialog.right || document.documentElement.scrollWidth > innerWidth;
  });
  check(!await cut(), "settings cut off on a phone");
  await page.click("#close-settings-modal");
  await page.evaluate(() => document.querySelector('.lang-btn[data-lang="uk"]').click());
  await openSettings("monitors");
  const english = await page.$$eval("#settings-dialog :is(label, strong, button, option, .settings-group-title, .status-tag, .status-note, .resource-meta span)",
    (nodes) => nodes.filter((n) => !n.children.length && /[a-z]{3}/i.test(n.textContent) && !/[а-яіїєґ]/i.test(n.textContent))
      .map((n) => n.textContent.trim()));
  const names = ["Anthropic", "Google Gemini", "OpenRouter / OpenAI", "http (Streamable HTTP JSON-RPC)", "Invoices [email_triage]",
    "+ GitHub MCP", "+ Web Fetch MCP", "+ Filesystem MCP", "+ Custom HTTP MCP"];
  check(!english.filter((text) => !names.includes(text)).length, "not translated: " + english.join(" | "));
  check(!await cut(), "translated settings cut off on a phone");
  if (errors.length) throw Error(errors.join(", "));
  return "Recipient, models, drafts, activity, settings and approval state OK";
}

test("late responses and dismissed approvals cannot cross resident views", async () => {
  const browser = await chromium.launch();
  try {
    const page = await browser.newPage();
    const base = "http://127.0.0.1:8000";
    await page.route(base + "/**", route => {
      const asset = route.request().url().slice(base.length);
      const file = { "/": "index.html", "/style.css": "style.css", "/app.js": "app.js" }[asset];
      return file ? route.fulfill({ path: path.join(__dirname, "../anima/web/static", file) }) : route.abort();
    });
    await checkUI(page, base);
  } finally {
    await browser.close();
  }
});
