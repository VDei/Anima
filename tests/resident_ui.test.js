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
  let states = 0;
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
    if (url === "/api/state") {
      states += 1;
      json = { beings: people, pending_approvals: approvals, ...settings };
    }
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
  check(await page.getAttribute("#btn-app-approve", "data-id") === "42" && (await banner.textContent()).includes("#42"), "approval changed during focus");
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
  approvals = [{ id: 48, being_id: "nora", action_type: "register_mcp", summary: "Notes", payload: { name: "notes", transport: "stdio", command: "sh", args: ["a"] } }];
  await refreshBanner();
  check((await banner.textContent()).includes("The files that it starts can be changed later"), "an approval seems to cover more than the command");
  approvals = [{ ...mail, id: 44 }];
  await page.evaluate(() => document.dispatchEvent(new Event("visibilitychange")));
  await page.waitForFunction(() => document.querySelector("#btn-app-reject").dataset.id === "44");
  const asked = states;
  await page.click("#btn-app-reject");
  await page.waitForFunction(() => document.querySelector("#toast").textContent.includes("Already decided"));
  check(states > asked, "a decision that was refused does not refresh the page");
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
  await page.click("#btn-send");
  check(await input.inputValue() === "/" && sent.every((m) => m.text !== "/"), "a slash was sent as a letter");
  await input.pressSequentially("mon");
  const completed = page.waitForRequest(base + "/api/message");
  await input.press("Enter");
  check((await completed).postDataJSON().text === "/monitors", "unfinished command sent");
  await page.waitForFunction(() => document.getElementById("chat-input").value === "");
  await input.pressSequentially("/mod");
  await page.click("#btn-send");
  check(await input.inputValue() === "/model " && sent.every((m) => m.text !== "/mod"), "half a command was sent as a letter");
  await input.fill("");

  // Enter in the fields of a new entry adds it, and an answer can be read over the dialog.
  const openSettings = async (section) => {
    await page.click("#btn-settings");
    await page.waitForSelector("#settings-dialog[open]");
    if (section) await page.click(`[data-section="${section}"]`);
  };
  Object.assign(settings, { connectors_enabled: false, telegram_chat_id: "42", quiet_hours_start: 22, provider_urls: { splash: "http://127.0.0.1:1/v1", unsloth: "http://127.0.0.1:2/v1" },
    federation_enabled: true, federation_listener: "[Errno 49] Can't assign requested address", connectors: { email_configured: true, email_problem: "login" } });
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
      await page.waitForFunction(() => document.getElementById("toast").textContent.includes("Connectors are off"))
        .catch(() => errors.push("a server that nobody can use looks connected"));
      check(await page.isVisible("#mcp-connectors-off"), "the list of servers does not say that connectors are off");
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
  check((await page.textContent("#badge-email")).includes("refuses the address or the password"), "a mailbox that cannot be read looks ready");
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
  await page.fill("#set-unsloth-url", "");  // back to the usual address
  await page.click('[data-section="integrations"]');
  await page.fill("#set-tg-chat", "");
  await page.click('[data-section="general"]');
  await page.fill("#set-quiet-start", "");
  await page.click("#settings-form button[type=submit]");
  check(await page.isVisible("#set-quiet-start") && !saves.length, "empty hour accepted");
  await page.fill("#set-quiet-start", "21");
  const partly = page.waitForResponse(base + "/api/settings");
  await page.click("#settings-form button[type=submit]");
  await partly;
  const reloaded = await page.waitForResponse(base + "/api/state");
  check(JSON.stringify(saves[0]) === JSON.stringify({ provider_urls: { splash: "http://127.0.0.1:3/v1", unsloth: "" }, github_token: "secret",
    telegram_chat_id: "", quiet_hours_start: 21, calendar_ics_urls: ["https://example.org/a,b.ics", "https://example.org/c.ics"] }),
  "wrong settings posted " + JSON.stringify(saves[0]));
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
  const names = ["Anthropic", "Google Gemini", "OpenRouter / OpenAI", "http (Streamable HTTP JSON-RPC)", "Invoices [email_triage]",
    "+ GitHub MCP", "+ Web Fetch MCP", "+ Filesystem MCP", "+ Custom HTTP MCP", "Anima", "Mica", "Nora", "openai:mica", "openai:updated", "primary"];
  const english = (await page.$$eval("aside *, header *, .tabs *, .composer *, #panel-activity > :first-child *, "
    + "#settings-dialog :is(label, strong, button, option, .settings-group-title, .status-tag, .status-note, .resource-meta span)",
  (nodes) => nodes.filter((n) => !n.children.length && /[a-z]{3}/i.test(n.textContent) && !/[а-яіїєґ]/i.test(n.textContent))
    .map((n) => n.textContent.trim()))).filter((text) => !names.includes(text));
  check(!english.length, "not translated: " + english.join(" | "));
  check(!await cut(), "translated settings cut off on a phone");
  if (errors.length) throw Error(errors.join(", "));
  return "Recipient, models, drafts, activity, settings and approval state OK";
}

/* One home whose data the test changes while somebody uses the page. */
async function checkLivePage(page, base) {
  page.setDefaultTimeout(5000);
  const errors = [];
  const check = (condition, name) => { if (!condition) errors.push(name); };
  const minute = (n) => new Date(Date.UTC(2026, 2, 17, 21, 30 + n)).toISOString();
  const letter = (id, sender_type, content, more = {}) => ({ id, sender_type, content, created_at: minute(id), ...more });
  const mica = { id: "primary", name: "Mica", model: "openai:mica", status: "sleeping" };
  const nora = { id: "nora", name: "Nora", model: "openai:nora", status: "sleeping" };
  const state = { beings: [mica, nora], pending_approvals: [], tts: { configured: true }, computer_use: { mode: "ask", active: false } };
  const life = { being: mica, notes: [1, 2].map((id) => ({ id, title: `Note ${id}`, content: "Text", versions: [{ content: "Before" }] })),
    messages: Array.from({ length: 60 }, (_, n) => letter(n + 1, n % 5 ? "being" : "creator", `Letter ${n + 1}. ` + "Some words. ".repeat(20))) };
  const monitor = { id: 5, name: "Calendar", kind: "calendar", enabled: true, interval_minutes: 15, problem: "Calendar file #1 unavailable." };
  const activity = { being_id: "primary", beings: [mica], monitors: [monitor], pending_approvals: [], life_signals: [] };
  let up = false;
  let changed = false;
  let refuse = false;
  let dreamt;
  const asked = [];
  const picture = await page.screenshot();  // as wide as a screen
  const silence = Buffer.concat([Buffer.from("RIFF"), Buffer.from(Uint32Array.of(80036).buffer), Buffer.from("WAVEfmt "),
    Buffer.from(Uint32Array.of(16).buffer), Buffer.from(Uint16Array.of(1, 1).buffer), Buffer.from(Uint32Array.of(8000, 8000).buffer),
    Buffer.from(Uint16Array.of(1, 8).buffer), Buffer.from("data"), Buffer.from(Uint32Array.of(80000).buffer), Buffer.alloc(80000, 128)]);
  await page.route(base + "/api/**", async (route) => {
    const url = route.request().url().slice(base.length);
    asked.push(url);
    if (!up) return route.abort();
    if (url === "/api/tts/60") return route.fulfill({ status: 503, json: { error: "The voice service is off." } });
    if (url.startsWith("/api/tts/")) return route.fulfill({ contentType: "audio/wav", body: silence });
    if (changed && url.includes("/files/")) return route.fulfill({ status: 410, json: { error: "The file has been changed since it was sent." } });
    if (url.endsWith("/files/0")) return route.fulfill({ contentType: "image/png", body: picture });
    if (url === "/api/message") {
      if (route.request().postDataJSON().text === "/dream") await new Promise((done) => { dreamt = done; });
      return route.fulfill({ json: { command: "/status", reply: route.request().postDataJSON().text === "/dream" ? "She has dreamt." : "Two residents, all asleep." } });
    }
    if (url === "/api/computer/allow" && refuse) return route.fulfill({ status: 400, json: { error: "This request is no longer waiting." } });
    const known = { "/api/state": state, "/api/beings/primary": life, "/api/activity?being=primary": activity,
      "/api/beings/nora": { being: nora, messages: [letter(900, "being", "I am Nora")] }, "/api/activity?being=nora": { ...activity, being_id: "nora" } };
    await route.fulfill({ json: known[url] || {} });
  });
  await page.addInitScript(() => {
    window.streams = [];
    window.EventSource = class extends EventTarget {
      static OPEN = 1;
      static CLOSED = 2;
      readyState = 1;
      constructor() { super(); window.streams.push(this); }
      close() { this.readyState = 2; }
    };
    window.news = (name) => window.streams.at(-1).dispatchEvent(new MessageEvent(name, { data: '{"data": {}}' }));
  });
  // News of the home, until the page shows the data of now. The model is only a mark in the header.
  let round = 0;
  const news = async (name = "life_signal") => {
    life.being = { ...mica, model: `openai:round-${++round}` };
    await page.evaluate((event) => window.news(event), name);
    await page.waitForFunction((model) => document.getElementById("open-model-modal").textContent.includes(model), life.being.model);
  };
  const feed = page.locator("#chat-feed");
  const place = () => feed.evaluate((box) => [Math.round(box.scrollTop), Math.round(box.scrollHeight - box.clientHeight - box.scrollTop)]);
  const tab = (name) => page.click(`[data-tab="${name}"]`);

  // The page is open before the home is there.
  await page.goto(base + "/");
  await page.waitForFunction(() => window.streams.length);
  await page.evaluate(() => window.news("error"));
  check(await page.textContent("#live-status") === "No connection to the home", "a home that does not answer looks alive");
  up = true;
  await news("open");
  check(await page.textContent("#live-status") === "Home alive · listening" && await page.textContent("#being-name") === "Mica",
    "the page stays empty when the home comes back");
  check((await feed.textContent()).includes("2026-03-17 23:31"), "times are not those of the reader");  // Kyiv, UTC+2

  // Letters: the newest one stays in view, and somebody who reads an older one stays there.
  check((await place())[1] < 2, "the newest letter is not shown");
  life.messages.push(letter(61, "being", "Newest letter"));
  await news();
  check((await place())[1] < 2, "a new letter is not followed");
  await feed.evaluate((box) => { box.scrollTop = 1200; });
  await page.evaluate(() => new Promise(requestAnimationFrame));
  await page.evaluate(() => getSelection().selectAllChildren(document.querySelectorAll("#chat-feed .md-body")[12]));
  const [before, chosen] = [await place(), await page.evaluate(() => String(getSelection()))];
  const top = () => page.evaluate(() => [...document.querySelectorAll("#chat-feed .msg-row")].find((row) => row.textContent.includes("Letter 13."))
    .getBoundingClientRect().top);
  await feed.evaluate((box) => { box.style.overflowAnchor = "none"; });  // Safari does not keep the place by itself
  const stood = await top();
  life.messages = [...life.messages.slice(1), letter(62, "being", "Another letter")];
  await news();
  check(Math.abs(await top() - stood) < 3, "the text moves away under the eyes of the reader");
  check(chosen.startsWith("Letter 13") && await page.evaluate(() => String(getSelection())) === chosen, "a refresh takes away the selected text");
  check((await page.textContent("#toast")).includes("below"), "a letter that is out of sight is not announced");
  check(Math.abs((await place())[1] - before[1]) < 400 && (await place())[1] > 1000, "a refresh moves the reader");
  await page.evaluate(() => { document.getElementById("toast").textContent = ""; document.querySelector('.lang-btn[data-lang="uk"]').click(); });
  await page.evaluate(() => document.querySelector('.lang-btn[data-lang="en"]').click());
  check(!(await page.textContent("#toast")) && (await place())[1] > 1000, "another language counts as a new letter");
  life.messages.push(letter(63, "creator", "My own letter"));
  await news();
  check((await place())[1] < 2, "the letter just written is out of sight");

  // What the home answers to a command stays where it was given.
  await page.fill("#chat-input", "/status");
  await page.click("#btn-send");
  await page.waitForFunction(() => document.querySelector("#chat-feed").textContent.includes("all asleep"));
  life.messages.push(letter(64, "being", "A letter after the command"));
  await news();
  const order = await feed.textContent();
  check(order.indexOf("My own letter") < order.indexOf("all asleep") && order.indexOf("all asleep") < order.indexOf("after the command"),
    "the answer to a command moves below newer letters");

  // The answer to a slow command is found at the end, also if somebody else was shown meanwhile.
  await page.fill("#chat-input", "/dream");
  await page.click("#btn-send");
  while (!dreamt) await page.waitForTimeout(20);
  await page.click('.being-item:has-text("Nora")');
  await page.waitForFunction(() => document.querySelector("#being-name").textContent === "Nora");
  dreamt();
  await page.waitForTimeout(150);
  await page.click('.being-item:has-text("Mica")');
  await page.waitForFunction(() => document.querySelector("#chat-feed").textContent.includes("has dreamt"));
  check((await page.locator("#chat-feed .msg-row").last().textContent()).includes("has dreamt"), "the answer to a slow command is out of sight");

  // What letters can hold.
  const sent = (filename, mime_type) => ({ kind: "room_file", room_path: "out/" + filename, filename, mime_type });
  life.messages.push(letter(65, "being", ["```python title=a.py", "print(1)", "```", "<https://example.org/a> and **[site](https://example.org/b)**",
    "logs/*old* and src\\*new*", "glob **/*.py or src/**/*.ts", "**Monday**/**Tuesday**, *he*/*she*, yes/**no**", "*...and then we left.*",
    "Run ```ls -la``` in the folder first.", "Then start this:", "```bash", "pip install anima", "```"].join("\n"), { attachments: [sent("chart.png", "image/png"), sent("report & plan.pdf", "application/pdf")] }));
  await news();
  const last = page.locator("#chat-feed .msg-row").last();
  check((await last.locator(".md-code-head span").allTextContents()).join() === "python,bash"
    && (await last.locator(".md-code-pre").allTextContents()).join() === "print(1),pip install anima", "code with a title is not shown as code");
  const words = await last.locator(".md-body").evaluate((node) => node.innerText);
  check(words.includes("glob **/*.py or src/**/*.ts") && words.includes("Monday/Tuesday, he/she, yes/no") && words.includes("\n...and then we left.")
    && words.includes("in the folder first.\nThen start this:"), "asterisks or backticks are read wrongly: " + words);
  check(await last.locator(".md-body a").evaluateAll((links) => links.map((a) => a.href).join()) === "https://example.org/a,https://example.org/b"
    && await last.locator("strong a").count() === 1 && !(await last.textContent()).includes("<https"), "links in brackets or in bold do not work");
  check((await last.textContent()).includes("logs/*old* and src\\*new*"), "asterisks of a path are lost");
  check(await last.locator("img").getAttribute("src") === "/api/messages/65/files/0"
    && await last.locator("a[download]").evaluate((a) => `${a.getAttribute("href")} ${a.download}`) === "/api/messages/65/files/1 report & plan.pdf",
  "files of a resident are not in the letter");

  await page.waitForFunction(() => document.querySelector("#chat-feed img").complete);
  await page.$eval("#chat-feed img", (img) => {
    img.style.minHeight = "500px";  // it is loaded before the page hears of its own move to the end
    img.closest("#chat-feed").dispatchEvent(new Event("scroll"));
    img.dispatchEvent(new Event("load"));
  });
  check((await place())[1] < 2, "a picture pushes the newest letter out of sight");

  // She has written on in the files since.
  changed = true;
  await last.locator("a[download]").evaluate((a) => { a.addEventListener("click", (ev) => ev.preventDefault()); a.click(); });
  await page.waitForFunction(() => document.getElementById("toast").textContent.includes("has been changed since"), null, { timeout: 3000 })
    .catch(() => errors.push("a file that cannot be had does not say why"));
  await last.locator("img").evaluate((img) => { img.src += "?again"; });
  await page.waitForFunction(() => !document.querySelector("#chat-feed img") && document.querySelector("#chat-feed").textContent.includes("chart.png: The file has been changed"),
    null, { timeout: 3000 }).catch(() => errors.push("a picture that cannot be had does not say why"));

  // One letter is read aloud at a time, and a voice that is missing says why.
  const listen = (text) => page.locator(".msg-row", { hasText: text }).getByRole("button");
  const aloud = async (text) => {
    await listen(text).click();
    await page.waitForTimeout(150);
    const quiet = await listen("Letter 59.").textContent();
    return page.$$eval(".msg-row", (rows, label) => rows.filter((row) => row.querySelector(".msg-meta button")
      && row.querySelector(".msg-meta button").textContent !== label).map((row) => row.querySelector(".md-body").textContent).join(), quiet);
  };
  const heard = [await aloud("Another letter"), await aloud("Newest letter"), await aloud("Newest letter")];
  check(heard.join("|") === "Another letter|Newest letter|", "read aloud: " + heard.join("|"));
  await listen("Letter 60.").click();
  await page.waitForFunction(() => document.getElementById("toast").textContent.includes("The voice service is off."), null, { timeout: 3000 })
    .catch(() => errors.push("a missing voice does not say why"));

  // Other tabs: an open entry stays open, the focus stays on its button, and a slow click still counts.
  await tab("notes");
  await page.click("#panel-notes .card:nth-child(2) summary");
  life.notes = [{ id: 3, title: "Note 3", content: "New", versions: [{ content: "Before" }] }, ...life.notes];
  await news();
  check(await page.$$eval("#panel-notes details", (all) => all.map((d) => d.open).join()) === "false,false,true", "a refresh closes what is open");
  await page.evaluate(() => getSelection().selectAllChildren(document.querySelector("#panel-notes h3")));
  await news();
  check(await page.evaluate(() => String(getSelection())) === "Note 3", "a refresh takes away a selection in a note that has not changed");
  await tab("activity");
  check((await page.textContent("#panel-activity")).includes("Calendar file #1 unavailable."), "a monitor that sees nothing looks fine");
  await page.focus("[data-check-id='5']");
  activity.life_signals = [{ category: "meeting_prep", severity: "info", title: "Lunch" }];
  activity.pending_approvals = [{ id: 1, being_id: "primary", action_type: "send_email", summary: "Mail", payload: {} }];
  await news();
  check(await page.evaluate(() => document.activeElement.dataset.checkId) === "5", "a refresh takes the focus away");
  check(await page.textContent("#activity-badge") === "1", "the number on the tab is not that of the tab");
  const button = await page.locator("[data-check-id='5']").boundingBox();
  await page.mouse.move(button.x + 5, button.y + 5);
  await page.mouse.down();
  activity.life_signals = [];
  const loaded = page.waitForResponse(base + "/api/activity?being=primary");
  await page.evaluate(() => window.news("life_signal"));
  await (await loaded).finished();
  await page.waitForTimeout(60);
  await page.mouse.up();
  await page.waitForTimeout(150);
  check(asked.includes("/api/monitors/5/check"), "a refresh swallows a slow click");
  activity.pending_approvals = [];

  // Access to the computer: another request does not take over the button of the first, and what is over is gone.
  const ask = (reason, minutes) => { state.computer_use = { mode: "ask", active: false, pending: { being_id: "primary", reason, minutes } }; };
  ask("Draw a plan", 10);
  await news();
  const allow = await page.waitForSelector("#btn-cu-allow");
  await allow.focus();
  await news();
  check(await allow.evaluate((node) => node.isConnected && node === document.activeElement), "the button to allow loses the focus for no reason");
  ask("Read the mail", 60);
  await news();
  check(!await allow.evaluate((node) => node.isConnected) && (await page.textContent("#cu-banner")).includes("Read the mail"),
    "another request for the computer takes over the pressed button");
  refuse = true;
  ask("Read the mail again", 60);  // it has changed once more, and the page does not know yet
  await page.focus("#btn-cu-allow");
  await page.keyboard.press("Enter");
  await page.waitForFunction(() => document.getElementById("toast").textContent.includes("no longer waiting"));
  await news();
  refuse = false;
  check(await page.isEnabled("#btn-cu-allow"), "after a refused click nothing can be allowed any more");
  ask("Read the mail", 60);
  await news();
  const allowed = page.waitForRequest(base + "/api/computer/allow");
  await page.click("#btn-cu-allow");
  check((await allowed).postData() === JSON.stringify({ minutes: 60, request: { being_id: "primary", reason: "Read the mail", minutes: 60 } }),
    "the home does not learn which request was allowed");
  state.computer_use = { mode: "ask", active: true, granted_to: ["primary"], granted_until: new Date().toISOString() };
  await news();
  check(await page.isVisible("#btn-cu-revoke"), "access to the computer is not shown");
  // One button denies a request that waits, and otherwise ends all access.
  for (const pending of [{ being_id: "nora", reason: "Draw a plan", minutes: 10 }, undefined]) {
    state.computer_use.pending = pending;
    await news();
    const sent = page.waitForRequest(base + "/api/computer/revoke");
    await page.click("#btn-cu-revoke");
    check((await sent).postData() === JSON.stringify({ request: pending }), "the button of a request does not say which one it denies");
  }
  await page.waitForTimeout(300);  // the click has refreshed the page, too
  state.computer_use.granted_until = new Date().toISOString();
  await news();
  state.computer_use = { mode: "ask", active: false };
  await page.waitForFunction(() => document.getElementById("cu-banner").hidden, null, { timeout: 4000 }).catch(() => errors.push("access that is over is still shown"));

  // A tab that nobody sees does not hold a connection.
  const hide = (hidden) => page.evaluate((value) => {
    Object.defineProperty(document, "hidden", { configurable: true, get: () => value });
    document.dispatchEvent(new Event("visibilitychange"));
    return [window.streams.length, window.streams.at(-1).readyState].join();
  }, hidden);
  const [away, back] = [await hide(true), await hide(false)];
  check(away.endsWith(",2") && back === `${Number(away.split(",")[0]) + 1},1`, `hidden tabs hold connections: ${away} ${back}`);

  // On a phone.
  await page.setViewportSize({ width: 360, height: 640 });
  await tab("letters");
  check(await page.$eval(".tabs", (tabs) => tabs.offsetHeight) < 50, "the tabs take several rows");
  changed = false;
  life.messages.push(letter(66, "being", "Once more", { attachments: [sent("chart.png", "image/png")] }));
  await news();
  await page.waitForFunction(() => document.querySelector("#chat-feed img")?.complete);
  check(await page.$eval("#chat-feed img", (img) => img.offsetWidth > 100 && img.getBoundingClientRect().right <= img.closest(".md-body, .msg").getBoundingClientRect().right),
    "a picture is wider than its letter");
  ask("Open the banking page and fill in the form for the transfer that we have talked about. ".repeat(4), 10);
  await news();
  check(await page.$eval("#cu-banner-text", (box) => {
    const line = parseFloat(getComputedStyle(box).lineHeight), shown = box.clientHeight / line % 1;
    return box.scrollHeight > box.clientHeight && shown > 0.2 && shown < 0.8;
  }), "nothing tells that a request goes on below");
  state.computer_use = { mode: "ask", active: false };
  life.room_files = [{ path: "letters/2026-12-25-from-the-landlord-about-the-heating.txt", size: 10 }];
  await news();
  await tab("room");
  check(await page.$$eval("#panel-room .section-row .btn", (all) => all.length && all.every((btn) => btn.offsetHeight < 40)), "the word on a button is broken");
  await tab("letters");
  await page.fill("#chat-input", "/");
  check(await page.$eval("#slash-menu", (menu) => menu.offsetHeight <= innerHeight * 0.25 && menu.scrollHeight >= menu.clientHeight), "the commands cover the letters");
  await page.fill("#chat-input", "");
  const bar = () => page.$eval("#sidebar", (box) => box.classList.contains("open"));
  const opened = [];
  for (const close of [() => page.mouse.click(330, 300), () => page.keyboard.press("Escape")]) {
    await page.click("#btn-toggle-sidebar");
    opened.push(await bar());
    await close();
    opened.push(await bar());
  }
  check(opened.join() === "true,false,true,false", "the side bar stays open: " + opened);
  // Settings with the keyboard: one sees which switch has the focus.
  await page.click("#btn-settings");
  await page.waitForSelector("#settings-dialog[open]");
  for (let n = 0; n < 40 && !await page.evaluate(() => document.activeElement.classList.contains("switch-input")); n++) await page.keyboard.press("Tab");
  check(await page.evaluate(() => getComputedStyle(document.activeElement.nextElementSibling).boxShadow) !== "none", "the focus on a switch cannot be seen");
  await page.click('[data-section="monitors"]');
  check((await page.textContent("#settings-monitors-list")).includes("Calendar file #1 unavailable."), "the settings hide what a monitor cannot read");
  if (errors.length) throw Error(errors.join("; "));
}

async function withPage(options, use) {
  const browser = await chromium.launch();
  try {
    const page = await browser.newPage(options);
    const base = "http://127.0.0.1:8000";
    await page.route(base + "/**", route => {
      const asset = route.request().url().slice(base.length);
      const file = { "/": "index.html", "/style.css": "style.css", "/app.js": "app.js" }[asset];
      return file ? route.fulfill({ path: path.join(__dirname, "../anima/web/static", file) }) : route.abort();
    });
    await use(page, base);
  } finally {
    await browser.close();
  }
}

test("late responses and dismissed approvals cannot cross resident views", () => withPage({}, checkUI));
test("the page stays usable while the home goes on", () => withPage({ timezoneId: "Europe/Kyiv" }, checkLivePage));
