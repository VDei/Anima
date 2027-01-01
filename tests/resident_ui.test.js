// Run with Node and Playwright installed: node --test tests/resident_ui.test.js
const { test } = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const http = require("node:http");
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
  let refusedId;
  let known = false;
  let approvals = [mail], queue = [];
  const decisions = [];
  let states = 0;
  let hold = null;
  let triageEnabled = false;
  const checks = [{ skipped: "web_disabled" }, { warnings: ["Partial calendar.", "Its server cannot be found."] },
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
      const wait = hold;
      hold = null;
      await wait;
    }
    if (url === "/api/settings") {
      const fields = request.postDataJSON();
      saves.push(fields);
      Object.assign(settings, fields);
    }
    if (url.startsWith("/api/approvals/")) {
      decisions.push(url);
      approvals = queue;
      if (url.endsWith("/44/reject") || url.endsWith("/49/approve")) {
        return route.fulfill({ status: 400, json: { error: `#${url.split("/")[3]} is already decided` } });
      }
    }
    if (["/api/mcp", "/api/peers", "/api/monitors"].includes(url)) {
      const entry = request.postDataJSON();
      added.push([url, entry.name]);
      if (entry.name === "slow") await new Promise((resolve) => { finishSlow = resolve; });
      json = { ok: true, server: { ...entry, missing_keys: entry.env_keys }, peer: entry, monitor: entry, sync: { ok: true, tools_count: 2 } };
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
        refusedId = request.postDataJSON().sent_id;
        return route.fulfill({ status: 413, json: { error: "Request too large" } });
      }
      sent.push(request.postDataJSON());
      if (known) json = { ok: true, duplicate: true };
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
      json = { being, messages: letters || [{ sender_type: "being", content: "letter-" + being.id }],
        episodes: ["done", "running", "failed", "interrupted"].map((status, id) => ({ id, status, trigger: "manual", model: "" })) };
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
  approvals = [{ ...mail, id: 47, payload: { ...mail.payload, to: "support@\u0430\u0440\u0440\u04cf\u0435.com" } }];
  await refreshBanner();
  check((await banner.textContent()).includes("server xn--80ak6aa92e.com, whose name can look like another one"), "he is not told that the address only looks like another one");
  approvals = [{ id: 48, being_id: "nora", action_type: "register_mcp", summary: "Notes", payload: { name: "notes", transport: "stdio", command: "sh", args: ["a"], holds_home: true } }];
  await refreshBanner();
  check((await banner.textContent()).includes("The files that it starts can be changed later"), "an approval seems to cover more than the command");
  check((await banner.textContent()).includes("Target: sh a\nThis folder holds the home itself."), "he is not told that a folder holds the home");
  for (const [id, action] of [["44", "reject"], ["49", "approve"]]) {
    approvals = [{ ...mail, id }];
    await page.evaluate(() => document.dispatchEvent(new Event("visibilitychange")));
    await page.waitForFunction((n) => document.querySelector("#btn-app-reject").dataset.id === n, id);
    const asked = states;
    await page.click("#btn-app-" + action);
    await page.waitForFunction((n) => document.querySelector("#toast").textContent.includes(`#${n} is already decided`), id);
    check(states > asked, `a refused decision to ${action} does not refresh the page`);
    await page.waitForFunction(() => document.querySelector("#approval-banner").hidden);
  }
  check(decisions.slice(1).join() === "/api/approvals/44/reject,/api/approvals/49/approve", "stale decision not refreshed");
  // The second half of a double click must not decide a request that has just taken the place of the first.
  queue = [{ ...mail, id: 47 }];
  approvals = [{ ...mail, id: 46 }];
  await page.evaluate(() => document.dispatchEvent(new Event("visibilitychange")));
  await page.waitForFunction(() => document.querySelector("#btn-app-reject").dataset.id === "46");
  await page.dblclick("#btn-app-reject", { delay: 150 });
  await page.waitForFunction(() => document.querySelector("#btn-app-reject").dataset.id === "47");
  check(decisions.length === 4 && decisions[3] === "/api/approvals/46/reject", "double click decided an unread request");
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
  for (const expected of ["Web access is off", "Partial calendar. Its server cannot be found.", "Inbox unavailable", "Read failed", "Checked"]) {
    await page.evaluate(() => document.querySelector("[data-check-id='5']").click());
    await page.waitForFunction(text => document.querySelector("#toast").textContent.includes(text), expected);
    await page.waitForFunction(() => !document.querySelector("[data-check-id='5']")?.disabled);
  }
  await page.click("#open-model-modal");
  check(await page.inputValue("#custom-model-input") === "openai:nora", "wrong model displayed");
  await page.waitForFunction(() => document.getElementById("model-dialog").textContent.includes("Unsloth needs a key"), null, { timeout: 3000 })
    .catch(() => errors.push("missing key not mentioned"));
  const chosen = (names, state) => page.$$eval(names, (all, key) => all.filter((one) => one.getAttribute(key) === "true").map((one) => one.dataset.role || one.dataset.section
    || one.dataset.tab || one.dataset.lang || one.querySelector(".being-item-name").textContent).join(), state);
  check(await chosen("#model-role-switch .role-btn", "aria-pressed") === "primary", "a screen reader is not told which circuit is chosen");
  check(await page.isHidden("#background-hint"), "the note about the background model stands beside the primary one");
  await page.click('[data-role="background"]');
  check((await page.textContent("#background-hint")).includes("reads your last letters") && await page.isVisible("#background-hint"),
    "he is not told that the background model reads his letters");
  check(await chosen("#model-role-switch .role-btn", "aria-pressed") === "background", "a screen reader hears of the wrong circuit");
  await page.click('[data-role="primary"]');
  check([await chosen(".tab", "aria-selected"), await chosen(".lang-btn", "aria-pressed"), await chosen(".being-item", "aria-current")].join() === "letters,en,Nora",
    "a screen reader is not told what is open");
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
  check(sent[1].sent_id && sent[1].sent_id === refusedId && sent[0].sent_id !== refusedId, "a letter that is sent again looks like another one");
  // Also if he has written to somebody else in between. But what he types anew is another letter, although it has the same words.
  const fails = async (words) => {
    await input.fill(words);
    rejectNext = true;
    await page.click("#btn-send");
    await page.waitForFunction(() => document.querySelector("#toast").textContent === "Request too large");
    return refusedId;
  };
  const goes = async () => {
    const answered = page.waitForResponse(base + "/api/message");
    await page.click("#btn-send");
    await answered;
    await page.waitForFunction(() => document.getElementById("chat-input").value === "");
    return sent.at(-1).sent_id;
  };
  const toMica = await fails("Yes.");
  await select("Nora");
  await page.waitForFunction(() => document.querySelector("#being-name").textContent === "Nora");
  await input.fill("And you?");
  await goes();
  await select("Mica");
  await page.waitForFunction(() => document.querySelector("#being-name").textContent === "Mica");
  check(await input.inputValue() === "Yes." && await goes() === toMica, "a letter to somebody else makes another one of this");
  const before = await fails("Yes.");
  await input.fill("");
  await input.fill("Yes.");
  check(await goes() !== before, "an answer with the same words as one before is taken for a copy of it");
  known = true;
  await input.fill("Hello?");
  await goes();
  await page.waitForFunction(() => document.querySelector("#toast").textContent.includes("had arrived already"), null, { timeout: 3000 })
    .catch(() => errors.push("a letter is dropped without a word"));
  known = false;
  sent.splice(2);
  // Photos that the home would refuse are not taken, and the page says why.
  const pick = (...sizes) => page.evaluate((all) => {
    const transfer = new DataTransfer();
    for (const size of all) transfer.items.add(new File([new Uint8Array(size)], size + ".png", { type: "image/png" }));
    const picker = document.querySelector("#chat-image-input");
    picker.files = transfer.files;
    picker.dispatchEvent(new Event("change"));
    return document.querySelectorAll(".attach-chip").length;
  }, sizes);
  await page.waitForFunction(() => !document.getElementById("chat-input").disabled);
  check(await pick(8 * 2 ** 20 + 1) === 0 && (await page.textContent("#toast")).includes("up to 8 MB"), "a photo above 8 MB is taken");
  check(await pick(6e6, 6e6) === 0 && await pick(8 * 2 ** 20) === 1, "the size of photos is judged wrongly");
  await page.click(".attach-chip button");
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
  let arrive;
  hold = new Promise((resolve) => { arrive = resolve; });
  await page.evaluate(() => document.dispatchEvent(new Event("visibilitychange")));
  for (let n = 0; hold && n < 300; n++) await page.waitForTimeout(10);  // until the home has been asked
  Object.assign(settings, { connectors_enabled: false, telegram_chat_id: "42", quiet_hours_start: 22, provider_urls: { splash: "http://127.0.0.1:1/v1", unsloth: "http://127.0.0.1:2/v1" },
    federation_enabled: true, federation_listener: "[Errno 49] Can't assign requested address", connectors: { email_configured: true, email_problem: "login" },
    mcp_servers: [{ id: 1, name: "Notes", transport: "stdio", command: "x" }], peers: [{ name: "tess", url: "http://127.0.0.1:1" }] });
  saves.length = 0;
  await openSettings("mcp");
  const refreshed = page.waitForResponse((answer) => answer.url().includes("/api/activity"));
  arrive();
  await (await refreshed).finished();
  await page.waitForTimeout(100);
  check(await page.isVisible("#mcp-connectors-off"), "an older answer that comes later takes the place of the newer one");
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
  // The home would replace an entry of the same name.
  for (const [section, field, name] of [["mcp", "#mcp-name", "notes"], ["federation", "#peer-name", "Tess"]]) {
    await page.click(`[data-section="${section}"]`);
    await page.fill(field, name);
    await page.press(field, "Enter");
    await page.waitForFunction((n) => document.getElementById("toast").textContent.includes(`“${n}” exists already`), name, { timeout: 3000 })
      .catch(() => errors.push("a name that is taken is not refused"));
    check(added.length === 3 && await page.inputValue(field) === name, "a second entry replaces the one of the same name");
    await page.fill(field, "");
  }
  settings.mcp_servers = settings.peers = [];
  await page.click('[data-section="monitors"]');
  await page.fill("#mon-name", "Shop");
  await page.fill("#mon-url", "https://shop.example.org/bike");
  await page.click(".switch-row:has(#mon-changes)");
  const watched = page.waitForRequest((request) => request.url().endsWith("/api/monitors"));
  await page.press("#mon-url", "Enter");
  check(JSON.stringify((await watched).postDataJSON().config) === '{"url":"https://shop.example.org/bike","track_change":true}', "nobody can have a price watched on the page");
  await page.waitForFunction(() => document.getElementById("mon-url").value === "" && !document.getElementById("mon-changes").checked);
  check(await page.evaluate(() => {
    const toast = document.getElementById("toast"), box = toast.getBoundingClientRect();
    toast.style.pointerEvents = "auto";  // clicks go through it, and so would this question
    return document.elementFromPoint(box.x + box.width / 2, box.y + box.height / 2)?.id === "toast";
  }), "message hidden behind the dialog");
  check((await page.textContent("#settings-monitors-title")).includes("Mica (primary)"), "monitors of an unnamed resident");
  check(await chosen('[role="tab"][data-section]', "aria-selected") === "monitors", "a screen reader is not told which settings are open");
  check((await page.textContent("#settings-triage-route")).includes("Nora (nora)"), "mail recipient not named");
  await page.click('[data-section="federation"]');
  check((await page.textContent("#badge-federation")).includes("Can't assign"), "closed port shown as active");
  check((await page.textContent("#badge-email")).includes("refuses the address or the password"), "a mailbox that cannot be read looks ready");
  // While one server is still starting, the next one can be typed in and is not lost.
  await page.click('[data-section="mcp"]');
  await page.fill("#mcp-name", "slow");
  await page.fill("#mcp-args", "-y @acme/notes");
  const slow = page.waitForRequest(base + "/api/mcp");
  await page.click("#btn-add-mcp");
  check((await slow).postDataJSON().args === "-y @acme/notes", "arguments with a blank between them become one");
  await page.fill("#mcp-name", "next");
  await page.click("#settings-form button[type=submit]");
  check(await page.isVisible("#mcp-name") && !saves.length, "second entry dropped by Save");
  finishSlow();
  await page.waitForFunction(() => document.getElementById("toast").textContent.includes("slow"));
  check(await page.inputValue("#mcp-name") === "next", "second entry erased by the first");
  // Without its key a server is added all the same. He has to learn it here: the server itself will call his key wrong.
  const lacksKey = "⚠ The home has no value for NOTES_KEY: set it in .env";
  settings.mcp_servers = [{ id: 1, name: "Notes", transport: "stdio", command: "notes", last_error: "exited early", missing_keys: ["NOTES_KEY"] }];
  await page.fill("#mcp-env-keys", "NOTES_KEY");
  await page.click("#btn-add-mcp");
  for (const [place, words] of [["#toast", `Added: next · 2 tools · ${lacksKey}`], ["#settings-mcp-list .resource-meta span", `notes · ⚠ exited early · ${lacksKey}`]]) {
    await page.waitForFunction(([where, text]) => document.querySelector(where)?.textContent.startsWith(text), [place, words], { timeout: 3000 })
      .catch(() => errors.push("a server without its key looks ready in " + place));
  }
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
  await page.fill("#key-openai", "sk-1");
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
  check(JSON.stringify(saves[0]) === JSON.stringify({ api_keys: { openai: "sk-1" }, provider_urls: { splash: "http://127.0.0.1:3/v1", unsloth: "" },
    github_token: "secret", telegram_chat_id: "", quiet_hours_start: 21, calendar_ics_urls: ["https://example.org/a,b.ics", "https://example.org/c.ics"] }),
  "wrong settings posted " + JSON.stringify(saves[0]));
  await reloaded.finished();
  await page.waitForFunction(() => !document.getElementById("settings-dialog").open);
  settings.morning_briefing_time = "07:15";  // changed elsewhere
  await openSettings("integrations");
  check(await page.inputValue("#set-github-token") === "" && await page.inputValue("#set-briefing-time") === "07:15",
    "settings opened with old values");
  // Something is approved and removed while the dialog is open. Of a list only what he adds or removes himself counts.
  const calendar = (name) => `https://example.org/${name}.ics`;
  settings.calendar_ics_urls = [calendar("approved"), calendar("c")];
  await page.fill("#set-cal-urls", [calendar("a,b"), calendar("mine")].join("\n"));
  saves.length = 0;
  await page.click("#settings-form button[type=submit]");
  await page.waitForFunction(() => !document.getElementById("settings-dialog").open);
  check(saves[0].calendar_ics_urls.join() === [calendar("approved"), calendar("mine")].join(), "Save drops what was approved meanwhile: " + saves[0].calendar_ics_urls);
  await openSettings("integrations");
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
  await page.waitForFunction(() => document.getElementById("being-meta").textContent.includes("спить"));  // it is drawn a moment after a click
  await openSettings("monitors");
  const names = ["Anthropic", "Google Gemini", "OpenAI", "OpenRouter", "http (Streamable HTTP JSON-RPC)", "Invoices [email_triage]",
    "+ GitHub MCP", "+ Web Fetch MCP", "+ Filesystem MCP", "+ Custom HTTP MCP", "Anima", "Mica", "Nora", "openai:mica", "openai:updated", "primary"];
  const english = (await page.$$eval("aside *, header *, .tabs *, .composer *, #panel-activity > :first-child *, #panel-journal :is(.badge, .card-text), "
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
  const sent = (filename, mime_type) => ({ kind: "room_file", room_path: "out/" + filename, filename, mime_type });
  const mica = { id: "primary", name: "Mica", model: "openai:mica", status: "sleeping", newest_letter: 60,
    state: { mood: "calm, a little tired, and curious about tomorrow" } };
  const nora = { id: "nora", name: "Nora", model: "openai:nora", status: "sleeping", newest_letter: 900 };
  const noras = { being: nora, first_letter: 890,
    messages: Array.from({ length: 30 }, (_, n) => letter(900 + n, "being", `${n ? "Again" : "Here"} is Nora. ` + "Some words. ".repeat(20))) };
  const state = { beings: [mica, nora], pending_approvals: [], tts: { configured: true }, computer_use: { mode: "ask", active: false } };
  const life = { being: mica, notes: [1, 2].map((id) => ({ id, title: `Note ${id}`, content: "Text", versions: 1 })),
    messages: Array.from({ length: 60 }, (_, n) => letter(n + 1, n % 5 ? "being" : "creator", `Letter ${n + 1}. ` + "Some words. ".repeat(20))) };
  const monitor = { id: 5, name: "Calendar", kind: "calendar", enabled: true, interval_minutes: 15, problem: "Calendar file #1 unavailable." };
  const activity = { being_id: "primary", beings: [mica], monitors: [monitor], pending_approvals: [], life_signals: [] };
  let up = false;
  let changed = false;
  let refuse = false;
  let gateway = false;
  let voiceReads = 0, brokenAudio = false, pendingVoice;
  let dreamt;
  let wholeDiary = { content: "It begins. It ends.", versions: [{ content: "It began.", saved_at: minute(1) }] };
  const dreams = [{ skipped: "busy" }, { skipped: "empty_reply" }, { consolidated: 3, insights: ["Trains"] }];
  const asked = [];
  const slowSteps = [];
  const picture = await page.screenshot();  // as wide as a screen
  const silence = Buffer.concat([Buffer.from("RIFF"), Buffer.from(Uint32Array.of(80036).buffer), Buffer.from("WAVEfmt "),
    Buffer.from(Uint32Array.of(16).buffer), Buffer.from(Uint16Array.of(1, 1).buffer), Buffer.from(Uint32Array.of(8000, 8000).buffer),
    Buffer.from(Uint16Array.of(1, 8).buffer), Buffer.from("data"), Buffer.from(Uint32Array.of(80000).buffer), Buffer.alloc(80000, 128)]);
  await page.route(base + "/api/**", async (route) => {
    const url = route.request().url().slice(base.length);
    asked.push(url);
    if (!up) return route.abort();
    if (url.startsWith("/api/tts/")) {
      voiceReads++;
      if (pendingVoice) await pendingVoice;
    }
    if (gateway) return route.fulfill({ status: 502, contentType: "text/html", body: "<html><h1>502 Bad Gateway</h1></html>" });
    if (url === "/api/tts/60") return route.fulfill({ status: 503, json: { error: "The voice service is off." } });
    if (url.startsWith("/api/tts/")) return route.fulfill({ contentType: "audio/wav", body: brokenAudio ? "invalid wave" : silence });
    if (changed && url.includes("/files/")) return route.fulfill({ status: 410, json: { error: "The file has been changed since it was sent." } });
    if (url.endsWith("/files/0")) return route.fulfill({ contentType: "image/png", body: picture });
    if (url === "/api/dream" && dreams.length === 1) await new Promise((done) => { dreamt = done; });
    if (url === "/api/dream") return route.fulfill({ json: dreams.shift() });
    if (url === "/api/beings/nora/letters?before=900") {
      return route.fulfill({ json: { messages: [letter(898, "being", "How are you?", { attachments: [sent("chart.png", "image/png")] }), letter(899, "being", "Words. ".repeat(200))] } });
    }
    if (url.startsWith("/api/beings/primary/room?path=")) {
      return route.fulfill({ json: url.endsWith(".png") ? { picture: "data:image/png;base64," + picture.toString("base64") } : { content: "Dear tenant" } });
    }
    if (url === "/api/beings/primary/notes/2") return route.fulfill({ json: { content: "Text", versions: [{ content: "Before", saved_at: minute(1) }] } });
    if (url === "/api/beings/primary/notes/4") return route.fulfill({ json: wholeDiary });
    if (url === "/api/beings/primary/wakings/7") {
      await new Promise((resolve) => { slowSteps.push(resolve); });
      return route.fulfill({ json: { steps: [{ role: "assistant", text: "Hello", tool_calls: [] }] } });
    }
    if (url === "/api/beings/primary/wakings/8") return route.fulfill({ json: { steps: [
      { role: "assistant", thinking: "Hm", text: "A thought. ".repeat(90), tool_calls: [{ name: "recall", arguments: { query: "tea" } }] },
      { role: "tool", tool_name: "recall", content: "Green tea" }] } });
    if (url === "/api/message" && state.paused) return route.fulfill({ json: { ok: true, paused: true } });
    if (url === "/api/message") {
      if (route.request().postDataJSON().text === "/dream") await new Promise((done) => { dreamt = done; });
      return route.fulfill({ json: { command: "/status", reply: route.request().postDataJSON().text === "/dream" ? "She has dreamt." : "Two residents, all asleep." } });
    }
    if (url === "/api/computer/allow" && refuse) return route.fulfill({ status: 400, json: { error: "This request is no longer waiting." } });
    const known = { "/api/state": state, "/api/beings/primary": life, "/api/activity?being=primary": activity,
      "/api/beings/nora": noras, "/api/activity?being=nora": { ...activity, being_id: "nora" },
      "/api/models": { local: [], cloud: [{ provider: "chatgpt", configured: false, examples: ["chatgpt:gpt-6.2-sol"] }] } };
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
    window.news = (name, data = {}) => window.streams.at(-1).dispatchEvent(new MessageEvent(name, { data: JSON.stringify({ data }) }));
    window.sounds = [];
    const play = HTMLMediaElement.prototype.play;
    HTMLMediaElement.prototype.play = function() { window.sounds.push(this); return play.call(this); };
  });
  // News of the home, until the page shows the data of now. The model is only a mark in the header.
  let round = 0;
  const news = async (name = "life_signal") => {
    nora.model = `openrouter:anthropic/claude-round-${++round}`;
    life.being = { ...mica, model: nora.model };
    await page.evaluate((event) => window.news(event), name);
    await page.waitForFunction((model) => document.getElementById("open-model-modal").textContent.includes(model), life.being.model);
  };
  const feed = page.locator("#chat-feed");
  const place = () => feed.evaluate((box) => [Math.round(box.scrollTop), Math.round(box.scrollHeight - box.clientHeight - box.scrollTop)]);
  const tab = (name) => page.click(`[data-tab="${name}"]`);
  const says = (text, name) => page.waitForFunction((words) => document.getElementById("toast").textContent.includes(words), text).catch(() => errors.push(name));
  const visit = async (name) => {
    await page.click(`.being-item:has-text("${name}")`);
    await page.waitForFunction((who) => document.querySelector("#being-name").textContent === who, name);
  };

  // The page is open before its script is there, and then before the home is.
  const later = (route) => route.fulfill({ contentType: "text/javascript", body: "" });
  await page.route("**/app.js*", later);
  await page.goto(base + "/");
  check((await Promise.all(["#chat-input", "#btn-attach-image", "#btn-send"].map((one) => page.isDisabled(one)))).every(Boolean), "he can write before anybody listens, and his words are replaced");
  await page.unroute("**/app.js*", later);
  await page.goto(base + "/");
  await page.waitForFunction(() => window.streams.length);
  await page.evaluate(() => window.news("error"));
  check(await page.textContent("#live-status") === "No connection to the home", "a home that does not answer looks alive");
  await page.click("#btn-settings");
  await page.waitForFunction(() => document.getElementById("toast").textContent === "No connection to the home");
  check(!await page.evaluate(() => document.getElementById("settings-dialog").open), "the settings show values that are not his");
  up = true;
  await news("open");
  check(await page.textContent("#live-status") === "Home alive · listening" && await page.textContent("#being-name") === "Mica",
    "the page stays empty when the home comes back");
  check((await feed.textContent()).includes("2026-03-17 23:31"), "times are not those of the reader");  // Kyiv, UTC+2
  check(!await page.$(".unread"), "on the first visit old letters are marked as new");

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
  check((await feed.textContent()).includes("Letter 1. "), "a letter on the page vanishes when a new one comes");
  check(Math.abs((await place())[1] - before[1]) < 400 && (await place())[1] > 1000, "a refresh moves the reader");
  await page.evaluate(() => { document.getElementById("toast").textContent = ""; document.querySelector('.lang-btn[data-lang="uk"]').click(); });
  await page.evaluate(() => document.querySelector('.lang-btn[data-lang="en"]').click());
  check(!(await page.textContent("#toast")) && (await place())[1] > 1000, "another language counts as a new letter");
  life.messages.push(letter(63, "creator", "My own letter"));
  await news();
  check((await place())[1] < 2, "the letter just written is out of sight");

  await page.evaluate(() => window.news("message_to_creator", { being_id: "primary", content: "I am back" }));
  check(await page.textContent("#news[role=status]") === "Mica: I am back", "a screen reader hears nothing of a letter in the open conversation");
  await page.evaluate(() => window.news("approval_requested", { summary: "Buy a ticket" }));
  check((await page.textContent("#news")).endsWith("Buy a ticket"), "a screen reader hears nothing of a request");

  // What the home answers to a command stays where it was given.
  await page.fill("#chat-input", "/status");
  await page.click("#btn-send");
  await page.waitForFunction(() => document.querySelector("#chat-feed").textContent.includes("all asleep"));
  life.messages.push(letter(64, "being", "A letter after the command"));
  await news();
  const order = await feed.textContent();
  check(order.indexOf("My own letter") < order.indexOf("all asleep") && order.indexOf("all asleep") < order.indexOf("after the command"),
    "the answer to a command moves below newer letters");

  // The button for her sleep says what has come of it.
  for (const words of ["awake or dreaming", "not a readable dream"]) {
    await page.click("#btn-dream");
    await says(words, "the page does not say what has come of her sleep: " + words);
  }
  await page.click("#btn-dream");
  await news("dream_started");
  check(await page.isDisabled("#btn-dream"), "a second click reads that nothing was consolidated while it is being done");
  dreamt();
  await says("episodes: 3 → insights: 1", "the page does not say that she has slept");
  // An input method needs Enter to confirm a word.
  const devtools = await page.context().newCDPSession(page);
  await page.focus("#chat-input");
  await devtools.send("Input.imeSetComposition", { text: "かな", selectionStart: 2, selectionEnd: 2 });
  await devtools.send("Input.dispatchKeyEvent", { type: "rawKeyDown", key: "Enter", code: "Enter", windowsVirtualKeyCode: 229 });
  check(await page.isEnabled("#chat-input") && await page.inputValue("#chat-input") === "かな", "a letter is sent before its last word is complete");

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
  life.messages.push(letter(65, "being", ["```python title=a.py", "print(1)", "```", "<https://example.org/a> and **[site](https://example.org/b)**",
    "logs/*old* and src\\*new*", "glob **/*.py or src/**/*.ts", "skip **/node_modules/** and **/dist,**/build, but read **/etc/hosts**",
    "**Monday**/**Tuesday**, *he*/*she*, yes/**no**", "*...and then we left.*",
    "Run ```ls -la``` in the folder first.", "Then start this:", "```bash", "pip install anima", "```",
    "[Source: https://example.org/c] (https://example.org/d). „https://example.org/e“ https://example.org/f_(g)[1]",
    "{\"url\": \"https://example.org/h\"} ~~https://example.org/i~~ ‹https://example.org/j› （https://example.org/k）。https://example.org/l。次"].join("\n"), { attachments: [sent("chart.png", "image/png"), sent("report & plan.pdf", "application/pdf")] }));
  await news();
  const last = page.locator("#chat-feed .msg-row").last();
  check((await last.locator(".md-code-head span").allTextContents()).join() === "python,bash"
    && (await last.locator(".md-code-pre").allTextContents()).join() === "print(1),pip install anima", "code with a title is not shown as code");
  const words = await last.locator(".md-body").evaluate((node) => node.innerText);
  check(words.includes("glob **/*.py or src/**/*.ts\nskip **/node_modules/** and **/dist,**/build, but read /etc/hosts\nMonday/Tuesday, he/she, yes/no\n...and then we left.")
    && words.includes("in the folder first.\nThen start this:"), "asterisks or backticks are read wrongly: " + words);
  check(await last.locator(".md-body a").evaluateAll((links) => links.map((a) => a.href).join()) === "https://example.org/a,https://example.org/b,https://example.org/c,https://example.org/d,https://example.org/e,https://example.org/f_(g)[1],https://example.org/h,https://example.org/i,https://example.org/j,https://example.org/k,https://example.org/l"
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
  await page.evaluate(() => {
    document.querySelector('.lang-btn[data-lang="uk"]').click();  // all letters are drawn anew, and the list is shorter until the picture is there
    const img = document.querySelector("#chat-feed img");
    img.style.minHeight = "400px";
    img.closest("#chat-feed").dispatchEvent(new Event("scroll"));
    img.dispatchEvent(new Event("load"));
  });
  check((await place())[1] < 2, "another language pushes the newest letter out of sight");
  await page.evaluate(() => document.querySelector('.lang-btn[data-lang="en"]').click());

  // The page is open on another device over plain http, where browsers offer no clipboard to it.
  await last.locator(".md-code-head button").first().click();
  await page.fill("#chat-input", "");
  await page.keyboard.press("ControlOrMeta+V");
  check(!await page.evaluate(() => isSecureContext) && await page.inputValue("#chat-input") === "print(1)", "code cannot be copied on another device");
  await page.fill("#chat-input", "");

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
  const paid = voiceReads;
  await listen("Letter 60.").click();
  await page.waitForFunction(() => document.getElementById("toast").textContent.includes("The voice service is off."), null, { timeout: 3000 })
    .catch(() => errors.push("a missing voice does not say why"));

  check(voiceReads === paid + 1, "voice failure fetched the same letter again");
  brokenAudio = true;
  await listen("Another letter").click();
  const idle = await listen("Letter 59.").textContent();
  await page.waitForFunction((label) => Array.from(document.querySelectorAll(".msg-row .msg-meta button")).every((btn) => btn.textContent === label),
    idle, { timeout: 3000 });
  check(voiceReads === paid + 2, "audio decode failure repeated synthesis");
  check(await listen("Another letter").textContent() === await listen("Letter 59.").textContent(), "broken audio is still playing");
  brokenAudio = false;

  const beforeStop = await page.evaluate(() => window.sounds.length);
  let finishVoice;
  pendingVoice = new Promise((resolve) => { finishVoice = resolve; });
  const slowVoice = listen("Another letter");
  const requested = page.waitForRequest("**/api/tts/62", { timeout: 3000 });
  await slowVoice.click();
  await requested;
  try {
    await slowVoice.click({ timeout: 1500 });
    check(await slowVoice.textContent() === idle, "could not stop a voice while it was loading");
  } finally {
    pendingVoice = null;
    finishVoice();
  }
  await page.waitForTimeout(150);
  check(await page.evaluate(() => window.sounds.length) === beforeStop, "stopped audio played when synthesis finished");

  // A proxy that answers in place of the home sends a page of its own, and he read what the browser thinks of it: "Unexpected token '<'".
  gateway = true;
  const toast = (words, name) => page.waitForFunction((all) => document.getElementById("toast").textContent === all, words, { timeout: 3000 }).catch(() => errors.push(name));
  for (const [language, words] of [["uk", "Немає зв'язку з домом"], ["en", "No connection to the home"]]) {
    await page.evaluate((name) => document.querySelector(`.lang-btn[data-lang="${name}"]`).click(), language);
    await page.click("#btn-pause");
    await toast(`${words} (HTTP 502)`, "nobody can tell that a proxy has answered: " + language);
    await listen("Letter 60.").click();
    await toast(words, "a letter that cannot be read aloud gives a riddle: " + language);
  }
  gateway = false;

  await listen("Another letter").click();
  await visit("Nora");
  check(await page.evaluate(() => window.sounds.length > 2 && window.sounds.every((sound) => sound.paused)), "a letter that has left the page is still read aloud");

  // Older letters come when he asks for them, and stay. What he reads keeps its place, also when their pictures arrive.
  changed = false;
  await feed.evaluate((box) => { box.scrollTop = 0; });
  await page.evaluate(() => new Promise(requestAnimationFrame));
  const older = feed.getByRole("button", { name: "Show older letters" });
  const first = () => feed.locator(".msg", { hasText: "Here is Nora" }).evaluate((node) => node.getBoundingClientRect().top);
  const stays = await first();
  const pictured = page.evaluate(() => new Promise((done) => { document.getElementById("chat-feed").addEventListener("load", done, { capture: true, once: true }); }).then(() => {}));
  await older.click();
  await pictured;
  check(Math.abs(await first() - stays) < 3 && await older.count() === 1, "older letters push away what he reads");
  noras.first_letter = 898;
  await news();
  check(await feed.locator(".msg").count() === 32 && (await feed.locator(".msg").first().textContent()).includes("How are you?") && !await older.count(),
    "older letters are not where they belong");
  // After a long absence some may be missing in between. Then the older ones have to be asked for again.
  noras.messages = [letter(990, "being", "Long after")];
  await news();
  check(!(await feed.textContent()).includes("How are you?") && await older.count() === 1, "letters are missing in between, and nothing says so");
  await visit("Mica");

  // Other tabs: an open entry stays open, the focus stays on its button, and a slow click still counts.
  await tab("notes");
  await page.click("#panel-notes .card:nth-child(2) summary");
  await page.waitForSelector("#panel-notes pre", { timeout: 3000 }).catch(() => errors.push("the earlier versions of a note do not come"));
  life.notes = [{ id: 3, title: "Note 3", content: "New", versions: 1 }, ...life.notes];
  await news();
  check(await page.$$eval("#panel-notes details", (all) => all.map((d) => `${d.open} ${d.textContent}`).join())
    === "false Previous versions (1),false Previous versions (1),true Previous versions (1)[2026-03-17 23:31]\nBefore", "a refresh closes what is open");
  await page.evaluate(() => getSelection().selectAllChildren(document.querySelector("#panel-notes h3")));
  await news();
  check(await page.evaluate(() => String(getSelection())) === "Note 3", "a refresh takes away a selection in a note that has not changed");
  life.notes = [{ id: 4, title: "Diary", content: "It begins. …", whole: 1500, versions: 1 }, ...life.notes];
  await news();
  const diary = page.locator("#panel-notes .card:nth-child(1)");
  await diary.locator("summary").nth(0).click();
  await page.waitForFunction(() => document.querySelector("#panel-notes .card").textContent.includes("It ends."), null, { timeout: 3000 })
    .catch(() => errors.push("the end of a long note cannot be read"));
  // Its earlier versions are a part of their own: they do not open with it, and both show what she writes meanwhile.
  life.notes = [{ id: 5, title: "Shopping", content: "Milk", versions: 0 }, ...life.notes];
  await news();
  const parts = () => page.$$eval("#panel-notes .card:nth-child(2) details", (all) => all.map((part) => part.open).join());
  check(await parts() === "true,false", "an open part of a note opens the other one");
  await page.locator("#panel-notes .card:nth-child(2) summary").nth(1).click();
  await page.waitForSelector("#panel-notes .card:nth-child(2) pre", { timeout: 3000 }).catch(() => errors.push("the earlier versions of a long note do not come"));
  wholeDiary = { content: "It begins. It goes on.", versions: [{ content: "It ends.", saved_at: minute(2) }] };
  life.notes = life.notes.map((note) => (note.id === 4 ? { ...note, whole: 1600, versions: 2 } : note));
  await news();
  await page.waitForFunction(() => {
    const [whole, versions] = document.querySelectorAll("#panel-notes .card:nth-child(2) details");
    return whole.textContent.includes("It goes on.") && versions.textContent.includes("It ends.");
  }, null, { timeout: 3000 }).catch(() => errors.push("an open part of a note shows what was there before"));
  await tab("activity");
  check((await page.textContent("#panel-activity")).includes("Calendar file #1 unavailable."), "a monitor that sees nothing looks fine");
  activity.monitors = [monitor, { ...monitor, id: 6, name: "Shop", problem: "", last_state: { down: true, error: "HTTP Error 503" } },
    { ...monitor, id: 7, name: "Old", enabled: false }];
  activity.mcp_servers = [{ name: "notes", transport: "stdio", enabled: true, last_error: "exited early" }, { name: "maps", transport: "http", enabled: false }];
  activity.recent_episodes = [{ id: 2, status: "running" }, { id: 1, status: "done" }];
  await news();
  const lines = await page.$$eval("#panel-activity .act-item", (items) => items.map((item) => item.textContent));
  for (const words of ["Shop · every 15 min⚠️ Service unavailable: HTTP Error 503Check now", "Old · every 15 min · offCheck now",
    "notesstdio · 0 tools · ⚠ exited early", "mapshttp · 0 tools · off"]) {
    check(lines.some((line) => line.endsWith(words)), "Activity does not say: " + words);
  }
  check(lines.at(-2).endsWith("(in progress)") && lines.at(-1).endsWith("(quiet waking)"), "a waking under way looks like one that is over");
  await page.focus("[data-check-id='5']");
  activity.habits = { telemetry: { sample_count: 3 }, profile: { preferences: ["No jazz"], open_hypotheses: ["Works at night?"] } };
  activity.life_signals = [{ category: "meeting_prep", severity: "info", title: "Lunch",
    summary: `<untrusted_external_content source="calendar">\n${"The room is on the second floor. ".repeat(12)}It overlaps with 'Dentist'.\n</untrusted_external_content>` }];
  activity.pending_approvals = [{ id: 1, being_id: "primary", action_type: "send_email", summary: "Mail", payload: {} }];
  await news();
  check(await page.evaluate(() => document.activeElement.dataset.checkId) === "5", "a refresh takes the focus away");
  check(await page.textContent("#activity-badge") === "1", "the number on the tab is not that of the tab");
  const known = await page.textContent("#panel-activity");
  check(known.includes("It overlaps with 'Dentist'.") && !known.includes("untrusted_external_content"), "he reads the frame of an alert, and not its end");
  check(known.includes("Preferences: No jazz") && known.includes("Guesses: Works at night?"), "he cannot see what she takes for his wishes");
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

  // The journal: a new waking comes on top, and what he reads keeps its place.
  const waking = (id) => ({ id, status: "done", trigger: "manual", model: "openai:mica", summary: "Slept well. ".repeat(30), steps: 2 });
  life.episodes = Array.from({ length: 12 }, (_, n) => waking(12 - n));
  await tab("journal");
  await news();
  const height = () => page.$eval('[data-key="waking8"]', (card) => card.getBoundingClientRect().top);
  await page.$eval('[data-key="waking8"]', (card) => { card.querySelector("details").open = true; card.scrollIntoView(); });
  await page.waitForSelector('[data-key="waking8"] pre').catch(() => errors.push("the steps of a waking do not come"));
  check(await page.$$eval('[data-key="waking8"] pre', (steps) => steps.map((step) => step.textContent).join("|"))
    === "[thinking]\nHm\n\n" + "A thought. ".repeat(90) + '\n\n→ recall({"query":"tea"})|← recall: Green tea', "the journal does not show what she has done");
  check(asked.filter((url) => url.includes("/wakings/")).join() === "/api/beings/primary/wakings/8", "the page loads wakings that nobody has opened");
  const read = await height();
  life.episodes = [waking(13), ...life.episodes];
  await news();
  check(Math.abs(await height() - read) < 3 && await page.$$eval('[data-key="waking8"] pre', (steps) => steps.length) === 2,
    "the entry that he reads in the journal moves away");
  await page.$eval("#panel-journal", (box) => { box.querySelector("details[open]").open = false; });
  // He opens one while she goes on, so the entry is made anew before its steps have come. On a phone that takes a while.
  await page.$eval('[data-key="waking7"] details', (entry) => { entry.open = true; });
  while (slowSteps.length < 1) await page.waitForTimeout(20);
  life.episodes = [{ ...waking(13), steps: 3 }, ...life.episodes.slice(1)];
  await news();
  while (slowSteps.length < 2) await page.waitForTimeout(20);
  for (const send of slowSteps) { send(); await page.waitForTimeout(100); }
  check(await page.$$eval('[data-key="waking7"] pre', (steps) => steps.map((step) => step.textContent).join()) === "Hello", "a waking stays empty that he has opened during a refresh");
  await page.$eval("#panel-journal", (box) => { box.querySelector("details[open]").open = false; box.scrollTop = 0; });
  life.episodes = [waking(14), ...life.episodes];
  await news();
  check(await page.$eval("#panel-journal", (box) => box.scrollTop) === 0, "a new waking is out of sight");

  // A letter that he does not see leaves a mark until he opens it.
  const marked = () => page.$$eval(".being-item, #btn-toggle-sidebar, .tab", (nodes) => nodes.filter((node) => node.matches(".unread") || node.querySelector(".unread"))
    .map((node) => node.id || node.dataset.tab || node.querySelector(".being-item-name").textContent).join());
  nora.newest_letter = 991;
  await page.evaluate(() => {
    document.getElementById("toast").hidden = true;
    window.news("message_to_creator", { being_id: "nora", content: "Please call me today" });
  });
  await says("Nora: Please call me today", "nobody tells of a letter from another resident");
  check(await page.evaluate(() => {
    const toast = document.getElementById("toast");
    toast.hidden = false;
    window.news("message_to_creator", { being_id: "nora", content: "And one more" });
    return toast.textContent;
  }) === "Nora: Please call me today", "a letter hides a message that he is just reading");
  mica.newest_letter = 67;
  await news();
  check(await marked() === "Mica,Nora,btn-toggle-sidebar,tab-letters", "letters that he has not seen are not marked: " + await marked());
  await tab("letters");
  await page.waitForFunction(() => !document.querySelector(".tab.unread"), null, { timeout: 3000 }).catch(() => {});
  check(await marked() === "Nora,btn-toggle-sidebar", "the mark does not go when the letters are opened: " + await marked());
  // Safari scrolls a box with the keyboard only if it can take the focus.
  const boxes = await page.$$eval("#chat-feed, .panel:not(.panel-chat)", (all) => all.map((one) => [one.tabIndex, document.getElementById(one.getAttribute("aria-labelledby"))?.textContent.trim()]));
  check(boxes.length === 8 && boxes.every(([at, name]) => at === 0 && name), "nobody can read on with the keyboard: " + JSON.stringify(boxes));

  // A paused home says so, and who is awake finishes her waking.
  Object.assign(state, { paused: true });
  Object.assign(activity, { paused: true, being: { ...mica, status: "awake" } });
  await news();
  check((await page.textContent("#live-status")).startsWith("Home paused") && (await page.textContent("#being-meta")).endsWith("paused"),
    "a paused home looks as if it listened");
  check(await page.textContent(".activity-header-bar .badge") === "paused · awake", "Activity does not say that she is awake in a paused home");
  await page.fill("#chat-input", "Hello?");
  await page.click("#btn-send");
  await says("Home paused: letters wait", "a letter to a paused home gets no answer and no reason");
  Object.assign(state, { paused: false });
  activity.paused = false;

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
  // Who has the computer stays in sight, with the button that ends it in its place, while another resident asks.
  const hour = new Date(Date.now() + 3600000).toISOString();
  state.computer_use = { mode: "ask", active: true, grants: { primary: hour } };
  await news();
  const stop = await page.locator("#btn-cu-revoke").boundingBox();
  check(stop && (await page.textContent("#cu-active")).includes("Mica") && !await page.isVisible("#cu-banner"), "access to the computer is not shown");
  const request = { being_id: "nora", reason: "Draw a plan", minutes: 10 };
  state.computer_use.pending = request;
  await news();
  check((await page.textContent("#cu-active")).includes("Mica") && (await page.textContent("#cu-banner")).includes("Nora"), "a request hides who has the computer");
  check(JSON.stringify(await page.locator("#btn-cu-revoke").boundingBox()) === JSON.stringify(stop), "a request moves the button that ends access");
  for (const [button, body, said] of [["#btn-cu-revoke", {}, "Computer Use revoked"], ["#btn-cu-deny", { request }, "Nora: Computer Use denied"]]) {
    const sent = page.waitForRequest(base + "/api/computer/revoke");
    await page.click(button);
    check((await sent).postData() === JSON.stringify(body), button + " says something else to the home");
    await page.waitForFunction((words) => document.getElementById("toast").textContent === words, said, { timeout: 3000 })
      .catch(() => errors.push(button + " does not say what it has done"));
  }
  nora.name = "mica";
  await news();
  check((await page.textContent("#cu-active-text")).endsWith("Mica (primary)"), "nobody can tell which of two residents has the computer");
  check((await page.textContent("#cu-banner-text")).includes("mica (nora)"), "nobody can tell which of two residents asks for the computer");
  nora.name = "Nora";
  state.computer_use = { mode: "ask", active: true, grants: { "": hour } };
  await news();
  check((await page.textContent("#cu-active-text")).endsWith("all residents"), "nobody can tell that everybody has the computer");
  await page.waitForTimeout(300);  // the click has refreshed the page, too
  state.computer_use = { mode: "ask", active: true, grants: { primary: hour, nora: new Date().toISOString() } };
  await news();
  check(!await page.isVisible("#cu-banner"), "a request that is decided is still shown");
  const ends = await page.$$eval("#cu-active-text > *", (all) => all.map((line) => line.textContent.split(" · ")));
  check(ends.map(([, who]) => who).join() === "Nora,Mica" && ends[0][0] !== ends[1][0], "nobody can tell whose access ends first");
  state.computer_use = { mode: "ask", active: true, grants: { primary: new Date(Date.now() + 2000).toISOString() } };
  await page.waitForFunction(() => document.getElementById("cu-active-text").children.length === 1, null, { timeout: 4000 })
    .catch(() => errors.push("a resident is still shown whose time is over"));
  state.computer_use = { mode: "ask", active: false };
  await page.waitForFunction(() => document.getElementById("cu-active").hidden, null, { timeout: 4000 })
    .catch(() => errors.push("access that is over is still shown"));

  // A tab that nobody sees does not hold a connection.
  const hide = (hidden) => page.evaluate((value) => {
    Object.defineProperty(document, "hidden", { configurable: true, get: () => value });
    document.dispatchEvent(new Event("visibilitychange"));
    return [window.streams.length, window.streams.at(-1).readyState].join();
  }, hidden);
  const [away, back] = [await hide(true), await hide(false)];
  check(away.endsWith(",2") && back === `${Number(away.split(",")[0]) + 1},1`, `hidden tabs hold connections: ${away} ${back}`);

  // On a tablet, or in a part of the screen, with long words.
  await page.evaluate(() => document.querySelector('.lang-btn[data-lang="uk"]').click());
  await news();
  for (const width of [1280, 1024, 910]) {
    await page.setViewportSize({ width, height: 700 });
    check(await page.$$eval(".topbar button", (all) => all.every((button) => button.getBoundingClientRect().right <= innerWidth)),
      `buttons are out of the window at ${width} px`);
  }
  await page.evaluate(() => document.querySelector('.lang-btn[data-lang="en"]').click());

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
  life.room_files = [{ path: "letters/2026-12-25-from-the-landlord-about-the-heating.txt", size: 10 }, { path: "photo.png", size: 10 }];
  life.older_files = 20;
  await news();
  await tab("room");
  check(await page.$$eval("#panel-room .section-row .btn", (all) => all.length && all.every((btn) => btn.offsetHeight < 40)), "the word on a button is broken");
  await page.click("#open-model-modal");
  check(await page.$eval("#btn-chatgpt-connect", (btn) => btn.offsetHeight > 0 && btn.offsetHeight < 40), "the word on the button for ChatGPT is broken");
  await page.waitForFunction(() => document.querySelector("#model-dialog .model-card-meta")?.textContent === "connect ChatGPT above first")
    .catch(() => errors.push("the ChatGPT models ask for a key"));
  // The end of the list can be reached, and a press on the switch does not scroll the dialog itself, which nothing would bring back.
  const pressed = async (width, height) => {
    await page.setViewportSize({ width, height });
    await page.$eval("#model-dialog .modal-body", (box) => { box.scrollTop = box.scrollHeight; });
    const row = await page.$eval("#custom-model-form .switch-row", (box) => { const { left, top, bottom } = box.getBoundingClientRect(); return { left, top, bottom }; });
    const end = await page.$eval("#model-dialog", (box) => box.getBoundingClientRect().bottom);
    await page.mouse.click(row.left + 10, (row.top + row.bottom) / 2);
    return row.bottom <= end && await page.$eval("#model-dialog", (box) => box.scrollTop) === 0;
  };
  await page.evaluate(() => document.querySelector('.lang-btn[data-lang="uk"]').click());
  check(await pressed(360, 640), "on a phone the end of the model dialog cannot be reached");
  check(await pressed(1280, 640), "a press on a switch scrolls the dialog away");
  await page.evaluate(() => document.querySelector('.lang-btn[data-lang="en"]').click());
  await page.setViewportSize({ width: 360, height: 640 });
  await page.click("#close-model-modal");
  for (const button of await page.$$("#panel-room .btn")) await button.click();
  await page.waitForFunction(() => document.querySelector("#panel-room pre")?.textContent === "Dear tenant" && document.querySelector("#panel-room img")?.naturalWidth)
    .catch(() => errors.push("a picture in a room is not shown"));
  check(await page.$eval("#panel-room", (box) => box.scrollWidth <= box.clientWidth), "a picture is wider than the room");
  await tab("letters");
  await devtools.send("Emulation.setTouchEmulationEnabled", { enabled: true });
  await page.fill("#chat-input", "Dear Mica,");
  await page.press("#chat-input", "Enter");
  check(await page.inputValue("#chat-input") === "Dear Mica,\n", "the return key of a phone sends an unfinished letter");
  // An iPhone zooms in on a field with a smaller text, and leaves the page like that. With a mouse nothing changes.
  const small = () => page.$$eval("textarea, select, input:not([type=checkbox], [type=file])", (all) => all.filter((field) => parseFloat(getComputedStyle(field).fontSize) < 16).map((field) => field.id));
  check(!(await small()).length, "a tap into a field zooms the page in: " + await small());
  await page.setViewportSize({ width: 844, height: 390 });
  await page.fill("#chat-input", "Dear Mica,\n".repeat(12));
  check(await page.$eval("#btn-send", (btn) => btn.getBoundingClientRect().bottom <= innerHeight), "a long letter pushes the button for sending off the screen");
  await page.setViewportSize({ width: 360, height: 640 });
  await devtools.send("Emulation.setTouchEmulationEnabled", { enabled: false });
  check((await small()).includes("chat-input") && (await small()).includes("mcp-url"), "the fields have grown with a mouse, too");
  await page.fill("#chat-input", "/");
  check(await page.$eval("#slash-menu", (menu) => menu.offsetHeight <= innerHeight * 0.25 && menu.scrollHeight >= menu.clientHeight), "the commands cover the letters");
  await page.fill("#chat-input", "");
  const bar = () => page.$eval("#sidebar", (box) => box.classList.contains("open"));
  const opened = [];
  // An iPhone makes no click of a tap on a text, unless an element below the body listens for it.
  await page.evaluate(() => document.body.addEventListener("click", (event) => event.stopPropagation()));
  for (const close of [() => page.mouse.click(330, 300), () => page.keyboard.press("Escape")]) {
    await page.click("#btn-toggle-sidebar");
    opened.push(await bar());
    await close();
    opened.push(await bar());
  }
  check(opened.join() === "true,false,true,false", "the side bar stays open: " + opened);
  await page.click("#btn-toggle-sidebar");
  await page.click("#btn-open-integrations");
  await page.click("#close-settings-modal");
  check(!await bar(), "the side bar lies over the page when the settings are closed");
  // Settings with the keyboard: one sees which switch has the focus.
  await page.click("#btn-settings");
  await page.waitForSelector("#settings-dialog[open]");
  for (let n = 0; n < 40 && !await page.evaluate(() => document.activeElement.classList.contains("switch-input")); n++) await page.keyboard.press("Tab");
  check(await page.evaluate(() => getComputedStyle(document.activeElement.nextElementSibling).boxShadow) !== "none", "the focus on a switch cannot be seen");
  await page.click('[data-section="monitors"]');
  check((await page.textContent("#settings-monitors-list")).includes("Calendar file #1 unavailable."), "the settings hide what a monitor cannot read");
  check((await page.textContent("#settings-monitors-list")).includes("Service unavailable: HTTP Error 503"), "a site that is down looks fine in the settings");
  await page.fill("#mon-name", "calendar");
  await page.press("#mon-name", "Enter");
  await says("“calendar” exists already", "a second monitor replaces the one of the same name");
  check(!asked.includes("/api/monitors"), "a monitor was replaced");
  await page.click('[data-section="integrations"]');
  check((await page.textContent("#tg-state")).includes("Whoever writes to the bot first"), "nobody says who can take the bot");
  await page.click("#close-settings-modal");
  // A cross removes its entry at the first press, and a screen reader said no more about it than "times".
  Object.assign(state, { mcp_servers: [{ id: 1, name: "maps", transport: "stdio", command: "maps" }], peers: [{ name: "tess", url: "http://127.0.0.1:1" }] });
  await news();
  await page.setInputFiles("#chat-image-input", { name: "cat.png", mimeType: "image/png", buffer: picture });
  await page.click("#btn-settings");
  const crosses = () => page.$$eval("button:not(.icon-btn)", (all) => all.filter((button) => button.textContent === "×")
    .map((button) => `${button.getAttribute("aria-label")}|${button.title}`).join());
  for (const [language, word] of [["uk", "Прибрати"], ["en", "Remove"]]) {
    await page.evaluate((name) => document.querySelector(`.lang-btn[data-lang="${name}"]`).click(), language);
    const all = ["cat.png", "maps", "tess", "Calendar", "Shop", "Old"].map((name) => `${word}: ${name}|${word}: ${name}`).join();
    await page.waitForFunction((wanted) => [...document.querySelectorAll("#settings-form button")].some((one) => one.title === wanted), `${word}: Old`, { timeout: 3000 }).catch(() => {});
    check(await crosses() === all, "nobody can hear what a cross removes: " + await crosses());
  }
  await page.click("#close-settings-modal");
  await page.click(".attach-chip button");
  state.telegram_problem = "HTTP 401: Unauthorized";
  await news();
  await page.click("#btn-settings");
  await page.click('[data-section="integrations"]');
  check((await page.textContent("#tg-state")).includes("the token is wrong: HTTP 401: Unauthorized"), "the page hides that Telegram does not know the token");
  Object.assign(state, { telegram_problem: "", telegram_stranger: "4711 (Olena), 4712 (Buy coins)" });
  await page.click("#close-settings-modal");
  await news();
  await page.click("#btn-settings");
  await page.click('[data-section="integrations"]');
  check((await page.textContent("#tg-state")).includes("4711 (Olena), 4712 (Buy coins). If you see your name there, enter the number before it here."), "the page hides that he writes from another chat");
  await page.click("#close-settings-modal");

  // A phone loads the page again when he comes back to it. Each resident keeps her draft and her mark until then.
  await page.setViewportSize({ width: 1280, height: 720 });
  nora.newest_letter = 992;
  await news();
  await page.fill("#chat-input", "A long letter to Mica");
  await page.reload();
  await page.waitForFunction(() => !document.getElementById("chat-input").disabled);
  check(await page.inputValue("#chat-input") === "A long letter to Mica" && await marked() === "Nora,btn-toggle-sidebar", "a draft or a mark is lost with the page");
  await visit("Nora");
  check(await page.inputValue("#chat-input") === "" && await marked() === "", "the draft has gone to somebody else");
  await page.fill("#chat-input", "Between us");
  for (const name of ["one.png", "two.png"]) await page.setInputFiles("#chat-image-input", { name, mimeType: "image/png", buffer: Buffer.from("pixels") });
  await page.click(".attach-chip button");
  await page.reload();
  await page.waitForFunction(() => !document.getElementById("chat-input").disabled);
  check(await page.inputValue("#chat-input") === "Between us" && (await page.textContent("#open-model-modal")).includes(nora.model), "the page has gone over to another resident");
  const lost = async (name) => check(new RegExp(`: ${name}$`).test(await page.textContent("#toast")), `he is not told that ${name} is gone: ${await page.textContent("#toast")}`);
  await lost("two.png");
  await page.setInputFiles("#chat-image-input", { name: "three.png", mimeType: "image/png", buffer: Buffer.from("pixels") });
  await page.reload();
  await page.waitForFunction(() => !document.getElementById("chat-input").disabled);
  await lost("three.png");
  // They have got a letter, but the page was thrown away before the home could say so.
  noras.messages.push(letter(993, "creator", "Good night, nora"), letter(995, "being", "Good night!"));
  life.messages.push(letter(994, "creator", "Good night, primary"));
  await page.evaluate(() => { for (const id of ["nora", "primary"]) { sessionStorage.setItem(`anima_draft_${id}`, `Good night, ${id}\n`); sessionStorage.setItem(`anima_draft_sent_${id}`, "992"); } });
  await page.reload();
  await page.waitForFunction(() => !document.getElementById("chat-input").disabled);
  const again = [await page.inputValue("#chat-input")];
  await visit("Mica");
  check((await page.inputValue("#chat-input")) + again === "", "a letter that has arrived can be sent a second time");
  life.messages.push(letter(996, "creator", "[Image attached]"));  // a picture without words, of which the page has heard nothing, either
  for (const [after, name] of [["995", "only.png"], ["996", "next.png"], [null, "later.png"]]) {
    await page.evaluate(([after, name]) => {
      sessionStorage.setItem("anima_draft_pictures_primary", name);
      if (after) sessionStorage.setItem("anima_draft_sent_primary", after);
    }, [after, name]);
    await page.reload();
    await page.waitForFunction(() => !document.getElementById("chat-input").disabled);
    // His last letter was a picture without words, too, and so the next one, which he had not sent, was taken for it.
    check((await page.textContent("#toast")).includes(name) === (after !== "995"), `${name}: ${await page.textContent("#toast")}`);
  }
  await page.fill("#chat-input", "A long letter to Mica");
  await page.setInputFiles("#chat-image-input", { name: "sent.png", mimeType: "image/png", buffer: Buffer.from("pixels") });
  await page.waitForFunction(() => !document.getElementById("btn-send").disabled);
  await page.click("#btn-send");
  await page.waitForFunction(() => !document.getElementById("chat-input").value && !document.getElementById("chat-input").disabled);
  await page.reload();
  await page.waitForFunction(() => !document.getElementById("chat-input").disabled);
  check(!(await page.textContent("#toast")).includes("sent.png"), "a picture that she has got counts as lost");
  check(await page.inputValue("#chat-input") === "", "a letter that was sent is there again as a draft");
  // After "Back" the browser itself fills in what he had chosen. The form said http, and asked for a command.
  await page.click("#btn-settings");
  await page.click('[data-section="mcp"]');
  await page.click('[data-preset="http"]');
  await page.goto(base + "/style.css");
  await page.goBack();
  await page.waitForFunction(() => !document.getElementById("chat-input").disabled);
  await page.click("#btn-settings");
  await page.click('[data-section="mcp"]');
  check(await page.inputValue("#mcp-transport") === "http" && await page.isVisible("#mcp-url") && !await page.isVisible("#mcp-command"),
    "the fields for a new server do not belong to what is chosen");
  if (errors.length) throw Error(errors.join("; "));
}

async function withPage(options, use, base = "http://127.0.0.1:8000") {
  const browser = await chromium.launch();
  try {
    const page = await browser.newPage(options);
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
test("the page stays usable while the home goes on", () => withPage({ timezoneId: "Europe/Kyiv" }, checkLivePage, "http://home.tail1234.ts.net"));

/* A small home for one of the promises below: what it answers, and what a press on the page changes in it (home.pressed). */
async function smallHome(page, base, { state, life, others = {} } = {}) {
  const mica = { id: "primary", name: "Mica", model: "openai:0", status: "sleeping" };
  const home = {
    posts: [],
    pressed: () => {},
    state: { beings: [mica], pending_approvals: [], ...state },
    life: { being: mica, messages: [], ...life },
    activity: { being_id: "primary" },
    // The page shows the data of now. The model is only a mark in the header.
    async news() {
      mica.model = `openai:${Number(mica.model.split(":")[1]) + 1}`;
      await page.evaluate(() => window.news());
      await page.waitForFunction((model) => document.getElementById("active-model-label").textContent === model, mica.model);
    },
  };
  await page.route(base + "/api/**", async (route) => {
    const url = route.request().url().slice(base.length);
    if (home.asleep) return;  // nobody answers
    if (route.request().method() === "POST") {
      home.posts.push(url);
      if (await home.pressed(url) === "lost") return route.abort();
      return route.fulfill({ json: { ok: true } });
    }
    const known = { "/api/state": home.state, "/api/beings/primary": home.life, "/api/activity?being=primary": home.activity, ...others };
    const answer = known[url] || {};
    await route.fulfill({ json: typeof answer === "function" ? answer() : answer });
  });
  await page.addInitScript(() => {
    window.EventSource = class extends EventTarget {
      static OPEN = 1;
      static CLOSED = 2;
      readyState = window.asleep ? 0 : 1;  // nobody answers
      constructor() { super(); window.streams = (window.streams || 0) + 1; window.news = (name = "life_signal") => this.dispatchEvent(new MessageEvent(name, { data: "{}" })); }
      close() { this.readyState = 2; }
    };
  });
  await page.goto(base + "/");
  await page.waitForFunction(() => document.getElementById("being-name").textContent === "Mica" && !document.getElementById("chat-input").disabled);
  return home;
}

// He pressed "Send" and went to another app. The phone threw the page away, and the home had the letter. Only that one is no draft any more.
test("a letter whose answer got lost is not there again as a draft", () => withPage({}, async (page, base) => {
  const home = await smallHome(page, base, { life: { messages: [{ id: 1, sender_type: "creator", content: "Yes" }] } });
  const again = async () => {
    await page.reload();
    await page.waitForFunction(() => document.getElementById("being-name").textContent === "Mica" && !document.getElementById("chat-input").disabled);
    return page.inputValue("#chat-input");
  };
  await page.fill("#chat-input", "Yes");  // as his last letter, and not sent yet
  assert.equal(await again(), "Yes");
  home.pressed = () => new Promise(() => { home.life.messages = [...home.life.messages, { id: 2, sender_type: "creator", content: "Yes" }]; });
  await page.click("#btn-send");
  await page.waitForFunction(() => document.getElementById("chat-input").disabled);
  assert.equal(await again(), "");
  home.pressed = () => { home.life.messages = [...home.life.messages, { id: 3, sender_type: "creator", content: "Yes" }]; };
  await page.fill("#chat-input", "Yes");
  await page.click("#btn-send");
  await page.waitForFunction(() => !document.getElementById("chat-input").value && !document.getElementById("chat-input").disabled);
  await page.fill("#chat-input", "Yes");  // once more, and this one has not gone out
  assert.equal(await again(), "Yes");
  // The line was bad. She had the letter, he sent it again when it stood among the others, and then the phone threw the page away.
  const send = async () => {
    await page.click("#btn-send");
    await page.waitForFunction(() => !document.getElementById("chat-input").disabled && document.getElementById("toast").textContent.includes("No connection"));
    await page.evaluate(() => { document.getElementById("toast").textContent = ""; });
  };
  home.pressed = () => { home.life.messages = [...home.life.messages, { id: 4, sender_type: "creator", content: "Yes" }]; return "lost"; };
  await send();
  await home.news();
  home.pressed = () => "lost";
  await send();
  assert.equal(await again(), "");
  // The same if he has taken the photo off and put it on again in between.
  const attach = async () => {
    await page.setInputFiles("#chat-image-input", { name: "a.png", mimeType: "image/png", buffer: Buffer.from("a photo") });
    await page.waitForFunction(() => !document.getElementById("btn-send").disabled);
  };
  await page.fill("#chat-input", "Look");
  await attach();
  home.pressed = () => { home.life.messages = [...home.life.messages, { id: 5, sender_type: "creator", content: "Look" }]; return "lost"; };
  await send();
  await home.news();
  await page.click("#attach-preview button");
  await attach();
  home.pressed = () => "lost";
  await send();
  assert.equal(await again(), "");
  assert.equal(await page.textContent("#toast"), "");
  // Or the phone threw the page away before he could send it once more.
  for (const [n, words, photo] of [[6, "Soon", false], [7, "This one", true]]) {
    await page.fill("#chat-input", words);
    if (photo) await attach();
    home.pressed = () => { home.life.messages = [...home.life.messages, { id: n, sender_type: "creator", content: words }]; return "lost"; };
    await send();
    await home.news();
    if (!photo) await attach();
    await page.click("#attach-preview button");
    if (photo) await attach();
    assert.equal(await again(), "");
    assert.equal(await page.textContent("#toast"), "");
  }
}));

// He closed the laptop with the home. Nobody ends the connections then: on his phone it said "Home alive", and his letter stood in a locked box for good.
test("a home that has fallen silent is no longer alive", () => withPage({}, async (page, base) => {
  const home = await smallHome(page, base);
  const later = (seconds) => page.evaluate((ms) => { const now = Date.now; Date.now = () => now() + ms; }, 1000 * seconds);
  const line = () => page.textContent("#live-status");
  await page.evaluate(() => window.news("home_status"));
  const alive = await line();
  await later(25);
  await page.evaluate(() => window.news("ping"));  // it says so every five seconds
  await page.waitForTimeout(5500);
  assert.equal(await line(), alive, "a home that answers counts as gone");
  // Some proxies keep back the news, and nothing else. Behind them each night of more than 20 seconds ended with "No connection to the home".
  let dreamt;
  home.pressed = () => new Promise((done) => { dreamt = done; });
  await page.click("#btn-dream");
  const asked = page.waitForRequest(base + "/api/state", { timeout: 8000 });
  await later(10);
  await asked;
  await later(6);
  await page.waitForFunction(() => window.streams > 1, null, { timeout: 8000 });
  dreamt();
  await page.waitForFunction(() => document.getElementById("toast").textContent, null, { timeout: 8000 });
  assert.match(await page.textContent("#toast"), /^Sleep consolidated/);
  home.pressed = () => new Promise(() => {});
  await page.fill("#chat-input", "Are you there?");
  await page.click("#btn-send");
  home.asleep = true;
  await page.evaluate(() => { window.asleep = true; });
  for (const again of [false, true]) {  // the stream that the page has opened anew stays silent as well
    if (again) await page.click("#btn-send");
    await page.waitForFunction(() => document.getElementById("chat-input").disabled);
    await later(25);
    await page.waitForFunction(() => !document.getElementById("chat-input").disabled, null, { timeout: 8000 });
    assert.equal(await page.inputValue("#chat-input"), "Are you there?");
    assert.match(await page.textContent("#toast"), /No connection/);
  }
  // The home is awake again. If a proxy never lets a stream begin, only the answers tell it, and the line went on saying "No connection to the home".
  home.asleep = false;
  await page.waitForFunction(() => document.getElementById("live-status").textContent.startsWith("Home alive"), null, { timeout: 8000 });
  // And what the home says about it stays as long as it takes to read it.
  await page.evaluate(() => { const real = window.setTimeout; window.waits = []; window.setTimeout = (what, ms, ...more) => { window.waits.push(ms); return real(what, ms, ...more); }; });
  await page.route(base + "/api/message", (route) => route.fulfill({ status: 400, json: { error: "word ".repeat(60) } }));
  await page.click("#btn-send");
  await page.waitForFunction(() => document.getElementById("toast").textContent.startsWith("word"));
  assert.ok(Math.max(...await page.evaluate(() => window.waits)) > 15000, "a long message is gone before he has read it");
}));

// The key of his model was revoked. The backup answered for weeks, and the page went on naming the model that he had chosen.
test("the page says that his model does not answer", () => withPage({}, async (page, base) => {
  const home = await smallHome(page, base, { life: { model_away: "HTTP 401: <b>the key</b> was revoked", model_away_since: "2026-12-20T08:05:00+00:00" } });
  const label = () => page.textContent("#active-model-label");
  await page.waitForFunction(() => /^⚠ no answer since 2026-12-\d\d \d\d:\d5\nopenai:0$/.test(document.getElementById("active-model-label").textContent));
  assert.match(await page.getAttribute("#active-model-label", "title"), /was revoked/);
  // `anthropic:claude-sonnet-4-5 (…` was all that he saw: the name of the model had left no room for the note.
  const mica = home.life.being;
  home.life.being = { ...mica, model: "openrouter:anthropic/claude-sonnet-4.5:thinking@high" };
  await page.evaluate(() => window.news());
  await page.waitForFunction(() => /answer.* 2026-12-\d\d \d\d:\d5\n.*claude/.test(document.getElementById("active-model-label").textContent));
  for (const width of [320, 375, 1280]) {
    await page.setViewportSize({ width, height: 700 });
    assert.ok(await page.$eval("#active-model-label", (label) => label.scrollWidth <= label.clientWidth && label.scrollHeight <= label.clientHeight + 1
      && label.getBoundingClientRect().right < innerWidth), `the note or the name is cut off at ${width} pixels`);
  }
  home.life.being = mica;
  await page.evaluate(() => window.news());
  await page.waitForFunction(() => document.getElementById("active-model-label").textContent.includes("openai"));
  await page.click("#open-model-modal");
  await page.waitForFunction(() => document.getElementById("model-circuit-summary").textContent);
  assert.match(await page.textContent("#model-circuit-summary"), /openai:0 \(no answer since 2026-12-\d\d \d\d:\d5: HTTP 401: <b>the key<\/b> was revoked\)/);
  home.life.model_away = "";
  await page.keyboard.press("Escape");
  await home.news();
  assert.equal(await label(), "openai:1");
}));

// He chose a model and closed the window. "There is no API key for openai here." went away with it, and his letters got no answer.
test("a message does not go away with the dialog in which it came up", () => withPage({}, async (page, base) => {
  await smallHome(page, base);
  await page.route(base + "/api/model", (route) => route.fulfill({ json: { role: "primary", model: "openai:x", problem: "There is no API key for openai here." } }));
  const said = page.locator("#toast", { hasText: "There is no API key" });
  for (const close of [() => page.click("#close-model-modal"), () => page.keyboard.press("Escape")]) {
    await page.evaluate(() => { document.getElementById("toast").textContent = ""; });
    await page.click("#open-model-modal");
    await page.fill("#custom-model-input", "openai:x");
    await page.click("#custom-model-form button[type=submit]");
    await said.waitFor({ timeout: 3000 });
    await close();
    await page.waitForFunction(() => !document.getElementById("model-dialog").open);
    await said.waitFor({ timeout: 1000 });
  }
}));

// Once this has arrived, a press before it has, too.
const settled = (page) => page.evaluate(() => fetch("/api/state").then(() => {}));
const under = (page, [x, y]) => page.evaluate(([left, top]) => {
  const button = document.elementFromPoint(left, top)?.closest("button");
  return button && (button.id || button.getAttribute("aria-label"));
}, [x, y]);
const middle = async (node) => { const { x, y, width, height } = await node.boundingBox(); return [x + width / 2, y + height / 2]; };

// He tapped twice on "Approve", and had also approved the next request, which he had not read. In the same way the computer went to somebody else,
// a second server was removed, and a letter was sent that was not finished. With a finger both taps can count as a first click.
test("a second tap does not decide what has just come under the finger", () => withPage({ viewport: { width: 375, height: 553 } }, async (page, base) => {
  const home = await smallHome(page, base);
  const request = (id) => ({ id, being_id: "primary", action_type: "external_action", summary: `Request ${id}`, payload: {} });
  const computer = (being_id) => ({ mode: "ask", active: true, grants: { nora: "2100-01-01T00:00:00+00:00" }, pending: { being_id, reason: "Draw a plan", minutes: 10 } });
  const server = (id) => ({ id, name: `server ${id}`, transport: "stdio", command: "x" });
  const quiet = { pending_approvals: [], computer_use: {}, mcp_servers: [] };
  for (const [button, next, first, then] of [
    ["#btn-app-approve", "btn-app-approve", { pending_approvals: [request(2), request(1)] }, { pending_approvals: [request(1)] }],
    ["#btn-cu-allow", "btn-cu-allow", { computer_use: computer("nora") }, { computer_use: computer("primary") }],
    ["#settings-mcp-list .danger", "Remove: server 2", { mcp_servers: [server(1), server(2)] }, { mcp_servers: [server(2)] }],
  ]) {
    await page.mouse.move(1, 1);
    Object.assign(home, { posts: [], pressed: () => Object.assign(home.state, quiet, then) });
    Object.assign(home.state, quiet, first);
    await home.news();
    if (button.includes("mcp")) await page.evaluate(() => document.getElementById("btn-open-integrations").click());
    const pressed = await page.waitForSelector(button);
    const place = await middle(pressed);
    await page.mouse.click(...place);
    await page.waitForFunction((node) => !node.isConnected, pressed);
    assert.equal(await under(page, place), next);
    await page.mouse.click(...place);
    await settled(page);
    assert.equal(home.posts.length, 1, `the second tap on ${button} counts: ${home.posts}`);
  }
  await page.keyboard.press("Escape");

  // A mail is on its way for some seconds, and meanwhile the next request is shown already.
  let sent;
  Object.assign(home, { posts: [], pressed: () => new Promise((done) => { sent = done; }) });
  Object.assign(home.state, quiet, { pending_approvals: [request(2), request(1)] });
  await home.news();
  const approve = await middle(await page.waitForSelector("#btn-app-approve[data-id='2']"));
  await page.mouse.click(...approve);
  await page.waitForTimeout(1100);
  home.state.pending_approvals = [request(1)];
  await home.news();
  await page.mouse.click(...approve);
  await settled(page);
  assert.deepEqual(home.posts, ["/api/approvals/2/approve"], "a request is approved that he has not read");
  // After a second it counts.
  home.pressed = () => Object.assign(home.state, quiet);
  await page.waitForTimeout(1000);
  await page.mouse.click(...approve);
  await page.waitForFunction(() => document.getElementById("approval-banner").hidden);
  assert.deepEqual(home.posts, ["/api/approvals/2/approve", "/api/approvals/1/approve"]);
  sent();

  // "Send" lies below "Save", and the cross of the next photo where that of the first one was.
  home.posts = [];
  await page.fill("#chat-input", "A letter that is not fini");
  await page.evaluate(() => document.getElementById("btn-settings").click());
  const save = await middle(await page.waitForSelector("#settings-form button[type=submit]"));
  await page.mouse.click(...save);
  await page.waitForFunction(() => !document.getElementById("settings-dialog").open);
  assert.equal(await under(page, save), "btn-send");
  await page.mouse.click(...save);
  await settled(page);
  assert.deepEqual(home.posts, ["/api/settings"], "a letter is sent that is not finished");
  for (const [n, name] of [[1, "cat.png"], [2, "dog.png"]]) {
    await page.setInputFiles("#chat-image-input", { name, mimeType: "image/png", buffer: Buffer.from("pixels") });
    await page.waitForFunction((all) => document.querySelectorAll(".attach-chip").length === all && !document.getElementById("btn-send").disabled, n);
  }
  const cross = await middle(await page.waitForSelector(".attach-chip button"));
  for (const left of ["Remove: cat.png", "Remove: dog.png"]) {
    assert.equal(await under(page, cross), left);
    await page.mouse.click(...cross);
  }
  assert.deepEqual(await page.locator(".attach-chip").allTextContents(), ["\u{1f5bc}\ufe0f dog.png×"], "both photos are gone");

  // A button farther away counts at once, and so does the keyboard. In Safari a press with Enter has a place, too.
  await page.setViewportSize({ width: 1000, height: 553 });
  home.posts = [];
  home.pressed = () => { home.state.pending_approvals.shift(); };
  home.state.pending_approvals = [request(6), request(5), request(4), request(3)];
  await home.news();
  const enter = () => page.$eval("#btn-app-reject", (button) => {
    const { x, y, width, height } = button.getBoundingClientRect();
    button.dispatchEvent(new MouseEvent("click", { bubbles: true, detail: 0, clientX: x + width / 2, clientY: y + height / 2 }));
  });
  for (const [id, press] of [[6, () => page.click("#btn-app-approve")], [5, () => page.click("#btn-app-reject")], [4, enter], [3, () => page.press("#btn-app-reject", "Enter")]]) {
    await page.waitForSelector(`#btn-app-reject[data-id="${id}"]`);
    await press();
  }
  await page.waitForFunction(() => document.getElementById("approval-banner").hidden);
  assert.deepEqual(home.posts.map((url) => url.slice(15)), ["6/approve", "5/reject", "4/reject", "3/reject"]);

  // So does the next button of the side bar, which has stood there all along.
  home.posts = [];
  const [wake, briefing] = [await page.locator("#btn-wake").boundingBox(), await page.locator("#btn-quick-briefing").boundingBox()];
  assert.ok(briefing.y - wake.y - wake.height < 30);
  await page.mouse.click(wake.x + 20, wake.y + wake.height - 4);
  await page.mouse.click(briefing.x + 20, briefing.y + 4);
  await settled(page);
  assert.equal(home.posts.length, 2, `the second press is dropped: ${home.posts}`);
}));

// Away from home, over a slow line, the photos of the conversation took all connections of his browser. "Send" and "Revoke" waited behind them for most of a minute.
test("a press does not wait for the photos of the conversation", async () => {
  const photos = [];  // those that the browser asks for. They come when the test says so
  let revoked;
  const pressed = new Promise((done) => { revoked = () => done("at once"); });
  const being = (id, name) => ({ id, name, model: "openai:x", status: "sleeping" });
  const people = [being("primary", "Mica"), being("nora", "Nora")];
  const letters = (who, count) => Array.from({ length: count }, (_, n) => ({ id: n + 1, sender_type: "creator", content: "Look!", attachments: [{ kind: "image", filename: `${who}${n}.png` }] }));
  const server = http.createServer((request, answer) => {
    const send = (data) => answer.writeHead(200, { "Content-Type": "application/json" }).end(JSON.stringify(data));
    if (request.url.startsWith("/api/media/")) return photos.push([request.url.slice(11), () => answer.writeHead(404).end()]);
    if (request.url === "/api/events") return answer.writeHead(200, { "Content-Type": "text/event-stream" }).write(": connected\n\n");
    if (request.url === "/api/computer/revoke") revoked();
    if (request.url === "/api/beings/primary") return send({ being: people[0], messages: letters("mica", 8) });
    if (request.url === "/api/beings/nora") return send({ being: people[1], messages: letters("nora", 1) });
    send({ beings: people, being_id: request.url.split("=")[1], pending_approvals: [],
      computer_use: { mode: "ask", active: true, grants: { nora: "2100-01-01T00:00:00+00:00" } } });
  });
  await new Promise((done) => { server.listen(0, "127.0.0.1", done); });
  try {
    await withPage({}, async (page, base) => {
      const asked = async (count) => {
        for (let n = 0; photos.length < count && n < 300; n++) await page.waitForTimeout(10);
        await page.waitForTimeout(100);  // no more than these
        return photos.map(([name]) => name).join();
      };
      await page.route(base + "/api/**", (route) => route.continue());
      await page.goto(base + "/");
      const first = await asked(2);
      await page.click("#btn-cu-revoke");
      assert.equal(await Promise.race([pressed, page.waitForTimeout(3000)]), "at once", "the resident goes on using his computer");
      assert.equal(first, "mica7.png,mica6.png", "not the two newest photos");
      assert.equal(await page.$$eval(".msg-img", (all) => all.filter((img) => !img.src && img.offsetWidth).length), 0, "photos that wait for their turn look broken");
      // Photos of somebody else do not hold up those that he sees now.
      await page.click('.being-item:has-text("Nora")');
      await page.waitForFunction(() => document.getElementById("being-name").textContent === "Nora");
      for (const [, come] of photos.splice(0)) come();
      assert.equal(await asked(1), "nora0.png", "photos are loaded that nobody sees");
    }, `http://127.0.0.1:${server.address().port}`);
  } finally {
    server.closeAllConnections();
    server.close();
  }
});

// He rode through a tunnel while the photos were loading. As long as the page stayed open, `📎 web_3f0c.png` stood in their place.
test("a photo comes as soon as the line is back", () => withPage({}, async (page, base) => {
  const photo = await page.screenshot();
  const home = await smallHome(page, base);
  let line = "broken";
  let asked = 0;
  await page.route(base + "/api/media/**", (route) => {
    asked += 1;
    if (line === "gone") return route.fulfill({ status: 404, json: { error: "Media not found" } });
    if (line === "back") return route.fulfill({ body: photo, contentType: "image/png" });
    if (line === "broken for a moment") line = "back";
    return route.abort();
  });
  const letters = (count) => { home.life.messages = Array.from({ length: count }, (_, n) => ({ id: n + 1, sender_type: "creator", content: "Look!", attachments: [{ kind: "image", filename: `web_${n + 1}.png` }] })); };
  const shown = (count) => page.waitForFunction((all) => [...document.querySelectorAll(".msg-img")].filter((img) => img.naturalWidth).length === all, count, { timeout: 3000 });
  await page.addStyleTag({ content: "#chat-feed { overflow-anchor: none; max-height: 90px; }" });  // Safari does not keep his place by itself
  letters(1);
  await home.news();
  await page.locator(".msg-file", { hasText: "web_1.png" }).waitFor();
  assert.ok(await page.$eval("#chat-feed", (feed) => feed.scrollHeight - feed.scrollTop - feed.clientHeight < 3), "the newest letter has gone out of view");
  line = "back";
  await home.news();
  await shown(1);
  line = "broken for a moment";
  letters(2);
  await home.news();
  await shown(2);
  // A file that is no longer there is not asked for again and again.
  line = "gone";
  letters(3);
  await home.news();
  await page.locator(".msg-file", { hasText: "web_3.png" }).waitFor();
  const before = asked;
  await home.news();
  await settled(page);
  assert.equal(asked, before);
  await shown(2);
}));

// His mouse was on "Approve" of request 3 when she asked for one more. All requests moved down by one, and his click approved number 4, which he had not read.
test("what is under his mouse stays there", () => withPage({ viewport: { width: 1100, height: 700 } }, async (page, base) => {
  const home = await smallHome(page, base);
  const request = (id) => ({ id, being_id: "primary", action_type: "send_email", summary: `Request ${id}`, payload: { from: "a@example.org", to: `office${id}@example.org`, subject: "Hello", body: "Text" } });
  const requests = (...ids) => { home.activity.pending_approvals = ids.map(request); };
  requests(8, 7, 6, 5, 4, 3, 2, 1);
  await home.news();
  await page.click('[data-tab="activity"]');
  const approve = page.locator('#panel-activity [data-key="approval3"] button').first();
  for (const ids of [[9, 8, 7, 6, 5, 4, 3, 2, 1], [9, 7, 6, 5, 4, 3, 2, 1]]) {
    await approve.scrollIntoViewIfNeeded();
    const place = await middle(await approve.elementHandle());
    await page.mouse.move(...place);
    requests(...ids);
    await home.news();
    await settled(page);
    assert.equal(await page.evaluate(([x, y]) => document.elementFromPoint(x, y).closest("[data-key]").dataset.key, place), "approval3");
  }
  // At the beginning of the list it cannot be kept there. Then the click does not count for a second.
  Object.assign(home, { posts: [] });
  requests(3, 2, 1);
  await home.news();
  await settled(page);
  await page.evaluate(() => { document.getElementById("panel-activity").scrollTop = 0; });
  const first = await middle(await page.locator('#panel-activity [data-key="approval3"] button').first().elementHandle());
  await page.mouse.move(...first);
  requests(2, 1);
  await home.news();
  await settled(page);
  if (await page.evaluate(([x, y]) => document.elementFromPoint(x, y).closest("[data-key]")?.dataset.key, first) === "approval2") {
    await page.mouse.click(...first);
    await settled(page);
    assert.deepEqual(home.posts, [], "a request is approved that he has not read");
  }
  // Elsewhere a click counts at once.
  requests(2);
  await home.news();
  await settled(page);
  await page.locator('#panel-activity [data-key="approval2"] button').nth(1).click();
  await settled(page);
  assert.deepEqual(home.posts, ["/api/approvals/2/reject"]);
  // A request for the computer goes below the one that he sees.
  await page.click('[data-tab="letters"]');
  home.state.pending_approvals = [request(1)];
  await home.news();
  const below = await middle(await page.waitForSelector("#btn-app-approve[data-id='1']"));
  home.state.computer_use = { mode: "ask", active: false, grants: {}, pending: { being_id: "nora", reason: "Draw a plan", minutes: 60 } };
  await home.news();
  await page.waitForSelector("#btn-cu-allow");
  assert.equal(await under(page, below), "btn-app-approve");
  // He has decided it by Telegram, and the other one comes up under his mouse. For a second a click does not count there.
  home.posts = [];
  await page.mouse.move(...below);
  home.state.pending_approvals = [];
  await home.news();
  await page.waitForFunction(() => document.getElementById("approval-banner").hidden);
  assert.equal(await under(page, below), "btn-cu-allow");
  await page.mouse.click(...below);
  await settled(page);
  assert.deepEqual(home.posts, [], "a click that was meant for another request gives her the computer");
  await page.waitForTimeout(1000);
  await page.mouse.click(...below);
  await settled(page);
  assert.deepEqual(home.posts, ["/api/computer/allow"]);
}));

// He had marked an address in a mail to copy it, and with the next event in the home the mark was gone.
test("what he has marked to copy stays marked", () => withPage({}, async (page, base) => {
  const home = await smallHome(page, base);
  home.life.notes = [{ id: 1, title: "Address", content: "Street of the Heroes 5, Lviv", updated_at: "2026-12-01T10:00:00+00:00" }];
  await home.news();
  await page.click('[data-tab="notes"]');
  await page.evaluate(() => {
    const walk = document.createTreeWalker(document.querySelector('#panel-notes [data-key="note1"]'), NodeFilter.SHOW_TEXT);
    while (!walk.nextNode().textContent.includes("Heroes"));
    getSelection().setBaseAndExtent(walk.currentNode, walk.currentNode.textContent.indexOf("Heroes"), walk.currentNode, walk.currentNode.textContent.indexOf(", Lviv"));
  });
  home.life.notes = [{ id: 2, title: "New", content: "Rain", updated_at: "2026-12-02T10:00:00+00:00" }, ...home.life.notes];
  await home.news();
  await page.waitForSelector('#panel-notes [data-key="note2"]');
  assert.equal(await page.evaluate(() => getSelection().toString()), "Heroes 5");
  // The same in Activity: the number of an account in an alert, and why a letter has not gone out.
  home.activity.life_signals = [{ id: 7, severity: "normal", category: "bill_invoice", title: "Bill", summary: "Account 26007233566001", created_at: "2026-12-01T10:00:00+00:00" }];
  home.activity.recent_deliveries = [{ id: 5, action_type: "send_email", status: "failed", result: "Refused by mx.example.org" }];
  await home.news();
  await page.click('[data-tab="activity"]');
  for (const [n, [key, words]] of [["signal7", "26007233566001"], ["result5", "mx.example.org"]].entries()) {
    await page.evaluate(([entry, text]) => {
      const walk = document.createTreeWalker(document.querySelector(`#panel-activity [data-key="${entry}"]`), NodeFilter.SHOW_TEXT);
      while (!walk.nextNode().textContent.includes(text));
      const from = walk.currentNode.textContent.indexOf(text);
      getSelection().setBaseAndExtent(walk.currentNode, from, walk.currentNode, from + text.length);
    }, [key, words]);
    home.activity.life_signals = [{ id: 8 + n, severity: "info", category: "weather", title: "Rain", summary: "Rain", created_at: "2026-12-02T10:00:00+00:00" }, ...home.activity.life_signals];
    await home.news();
    await page.waitForSelector(`#panel-activity [data-key="signal${8 + n}"]`);
    assert.equal(await page.evaluate(() => getSelection().toString()), words);
  }
}));

// Of 3,204 immutable memories 40 stood there, and nothing said that there are more.
test("a list that is cut says how many entries are older", () => withPage({}, async (page, base) => {
  const home = await smallHome(page, base);
  const at = "2026-12-01T10:00:00+00:00";
  Object.assign(home.life, { memories: [{ id: 1, kind: "note", importance: 3, content: "Tea", created_at: at }], mental_models: [{ id: 1, subject: "Anna", summary: "Calm", updated_at: at }],
    episodes: [{ id: 1, trigger: "timer", status: "done", model: "m", summary: "Quiet", started_at: at }] });
  const said = async (tab) => {
    await page.click(`[data-tab="${tab}"]`);
    return page.locator(`#panel-${tab} > p.muted`).allTextContents();
  };
  await home.news();
  assert.deepEqual([await said("positions"), await said("journal")].flat().filter((text) => /older/i.test(text)), []);
  home.life.older = { memories: 3164, mental_models: 28, episodes: 2380 };
  await home.news();
  assert.deepEqual((await said("positions")).slice(-2), ["Older ones that are not listed here: 28", "Older ones that are not listed here: 3164"]);
  assert.deepEqual(await said("journal"), ["Older ones that are not listed here: 2380"]);
  // `What has changed your mind?` It stood nowhere on the page.
  home.life.positions = [{ id: 1, topic: "Moving", stance: "He should go.", reasoning: "A good offer.", confidence: 0.7, counterargument: "", held_before: "We stay.", changed_by: "Olena told him." }];
  await home.news();
  await page.click('[data-tab="positions"]');
  await page.waitForSelector('[data-key="position1"]');
  assert.equal(await page.textContent('[data-key="position1"] .card-text'), "He should go.\n\nA good offer.\n\nBefore that: We stay.\n\nReason for the change: Olena told him.");
}));

// In a form she read "on" for every checkbox, whether it was checked or not, and a timetable or a YAML file had lost its columns and its levels.
test("in her browser she reads a page as it shows itself", () => withPage({}, async (page) => {
  const script = /_DOM_INSPECT_JS = r"""\n([\s\S]*?)"""/.exec(fs.readFileSync(path.join(__dirname, "../anima/tools/browser.py"), "utf8"))[1].trim();
  const read = async (html) => {
    await page.route("http://shop.example/**", (route) => route.fulfill({ contentType: "text/html", body: route.request().url().endsWith("/") ? `<!doctype html>${html}` : "" }));
    await page.goto("http://shop.example/");
    return page.evaluate(`(${script})()`);
  };
  const form = await read(`<label>Name <input value="Ada"></label> <label for="to">Country</label> <select id="to"><option>Austria<option selected>Ukraine</select>
    <label><input type="checkbox" checked> News</label> <label><input type="checkbox"> Terms</label> <div role="checkbox" aria-checked="true">Insurance</div>
    <button role="switch" aria-checked="false" aria-label="Night mode"></button> <input type="password" value="a1B2" placeholder="Password"> <input type="submit" value="Send">
    <label>Card <select><option>Visa<option label="Mastercard">Master</select></label> <input name="q"> <textarea placeholder="Remarks">hello</textarea>`);
  assert.deepEqual(form.elements.map(({ kind, label }) => `${kind}: ${label}`), ["input: Name = Ada", "select: Country = Ukraine (one of: Austria | Ukraine)", "input:checkbox: News (chosen)",
    "input:checkbox: Terms (not chosen)", "checkbox: Insurance (chosen)", "switch: Night mode (not chosen)", "input:password: Password", "input:submit: Send", "select: Card = Visa (one of: Visa | Mastercard)",
    "input: q", "textarea: Remarks = hello"]);
  const page2 = await read(`<pre>web:\n  image: nginx\nall:\n\tgcc  -o x</pre><table><tr><td>a</td><td></td><td>c</td></tr></table>
    <iframe src="/ad" width="300" height="250"></iframe><iframe src="/pay?id=1" width="600" height="300"></iframe><iframe width="900" height="900"></iframe>`);
  assert.equal(page2.text, "web:\n  image: nginx\nall:\n\tgcc  -o x\na | | c");
  assert.deepEqual(page2.frames, ["http://shop.example/pay?id=1"]);
  // Elements that the site has made itself, one inside the other. What stands further up is read first.
  const own = await read(`<h1>Shop</h1><x-foot></x-foot><x-alert hidden></x-alert><div style="display: none"><x-alert></x-alert></div><x-window><x-alert></x-alert></x-window><x-later><x-alert></x-alert></x-later><x-card><b>In your basket: 1</b></x-card><script>
    const made = (name, html) => customElements.define(name, class extends HTMLElement { connectedCallback() { this.attachShadow({ mode: "open" }).innerHTML = html; } });
    made("x-price", "<style>b { color: red }</style><b>49 EUR</b>");
    made("x-alert", "<style>:host([hidden]) { display: none }</style><p>Payment failed</p>");
    made("x-card", "<p>Teapot</p><x-price></x-price><p hidden>Sold out</p><slot></slot><button>Buy</button><table><tr><td>Tea</td><td></td><td>5</td></tr></table>");
    made("x-window", "<div hidden><slot></slot></div>");
    made("x-later", "<p hidden>It draws a place for this only when it is open</p>");
    made("x-foot", "<a style='position: absolute; top: 700px' href='/help'>Help</a>");
  </script>`);
  assert.equal(own.text.replace(/\n+/g, "\n"), "Shop\nIn your basket: 1\nHelp\nTeapot\nBuy\nTea | | 5\n49 EUR");
  assert.deepEqual(own.elements.map(({ kind, label }) => `${kind}: ${label}`), ["link: Help", "button: Buy"]);
}));

// He was reading a long mail that waited for him, or her report, and with every event in the home the text jumped back to its first line.
test("a long text stays where he reads it", () => withPage({}, async (page, base) => {
  const long = "A line of a long text.\n".repeat(100);
  const steps = [{ role: "assistant", thinking: long, tool_calls: [] }, { role: "assistant", text: long, tool_calls: [] }];
  const home = await smallHome(page, base, { others: {
    "/api/beings/primary/room?path=report.md": () => ({ content: long, shown: 512000, size: 1053015 }),
    "/api/beings/primary/wakings/1": () => ({ steps }),
  } });
  home.activity.pending_approvals = [{ id: 1, being_id: "primary", action_type: "send_email", summary: "Mail", payload: { body: long } }];
  home.life.episodes = [{ id: 1, status: "running", trigger: "creator", model: "", steps: 2 }];
  home.life.room_files = [{ path: "report.md", size: 2000 }];
  await home.news();
  for (const [tab, open, at, event] of [
    ["activity", "", 0, () => { home.activity.life_signals = [{ severity: "info", category: "weather", title: "Rain" }]; }],
    ["journal", "summary", 1, () => { home.life.episodes = [{ id: 2, status: "running", trigger: "manual", model: "" }, ...home.life.episodes]; }],
    ["journal", "", 1, () => { home.life.episodes[1].steps = steps.push({ role: "tool", tool_name: "recall", content: "Tea" }); }],
    ["room", "button", 0, () => { home.life.room_files = [{ path: "new.md", size: 1 }, ...home.life.room_files]; }],
  ]) {
    await page.click(`[data-tab="${tab}"]`);
    if (open) await page.click(`#panel-${tab} ${open}`);
    const boxes = page.locator(`#panel-${tab} .code-view`);
    await boxes.nth(at).evaluate((box) => { box.scrollTop = 700; });
    const answered = open || at ? page.waitForResponse((answer) => /room|wakings/.test(answer.url())) : null;  // what he has opened is fetched anew
    event();
    await home.news();
    await answered;
    await settled(page);
    assert.equal(await boxes.nth(at).evaluate((box) => box.scrollTop), 700, `the text jumps in ${tab}`);
    if (at) assert.equal(await boxes.nth(0).evaluate((box) => box.scrollTop), 0, "another text goes along");
  }
  assert.match(await page.textContent("#panel-room"), /The file is longer. Shown are its first 512,000 \/ 1,053,015 B\./);
}));

// He lets no site keep anything ("Block all cookies"). The page showed a locked letter box and no name, and said nothing.
test("the page works in a browser that keeps nothing for it", async () => {
  for (const how of ["refuses", "has none", "is full"]) {
    await withPage({}, async (page, base) => {
      await page.addInitScript((how) => {
        if (how === "is full") {
          Storage.prototype.setItem = () => { throw new DOMException("The quota has been exceeded.", "QuotaExceededError"); };
          return;
        }
        for (const name of ["localStorage", "sessionStorage"]) {
          Object.defineProperty(window, name, { get() { if (how === "has none") return null; throw new DOMException("The operation is insecure.", "SecurityError"); } });
        }
      }, how);
      page.setDefaultTimeout(5000);
      const home = await smallHome(page, base);
      await page.click('[data-lang="uk"]');
      await page.fill("#chat-input", "Hello");
      await page.click("#btn-send");
      await page.waitForFunction(() => !document.getElementById("chat-input").value);
      assert.ok(home.posts.includes("/api/message"));
      assert.equal(await page.textContent("#btn-settings"), "Налаштування");
    });
  }
});

// He chose the dark theme, and it was gone again as soon as he looked at another tab in which the page was open, too.
test("another tab follows the theme that he has chosen, and does not undo it", () => withPage({}, async (page, base) => {
  const home = await smallHome(page, base);
  const theme = () => page.evaluate(() => [document.documentElement.dataset.theme, localStorage.getItem("anima_ui_theme")].join());
  for (const chosen of ["dark", "light"]) {
    await page.evaluate((name) => localStorage.setItem("anima_ui_theme", name), chosen);  // in the other tab
    await home.news();
    assert.equal(await theme(), `${chosen},${chosen}`);
  }
  await page.click("#btn-theme");
  assert.equal(await theme(), ",auto");  // the one after "light"
}));

// On a phone held sideways, "Send" lay below the edge as long as a request waited, and nothing scrolled. Without a request nothing has to.
test("on a phone held sideways everything can be reached", () => withPage({}, async (page, base) => {
  const home = await smallHome(page, base);
  const waiting = [{ id: 1, being_id: "primary", action_type: "send_email", summary: "Mail", payload: { body: "The heating is cold. ".repeat(30) } }];
  // How far the page scrolls, whether its tabs are whole, and whether "Send" can be pressed at the end
  const look = () => page.evaluate(() => {
    const send = document.getElementById("btn-send"), scrolls = [];
    for (let box = send.parentElement; box; box = box.parentElement) {
      if (getComputedStyle(box).overflowY === "auto") {
        scrolls.push(box.scrollHeight - box.clientHeight);
        box.scrollTop = box.scrollHeight;
      }
    }
    const { left, top, width, height } = send.getBoundingClientRect(), tab = document.querySelector(".tab");
    return { scrolls: Math.max(0, ...scrolls), tabs: tab.parentElement.parentElement.clientHeight > tab.offsetHeight,
      send: [0.1, 0.9].every((part) => send.contains(document.elementFromPoint(left + width / 2, top + height * part))) };
  });
  const photo = async (n) => {
    await page.setInputFiles("#chat-image-input", { name: `IMG_20261226_18300${n}.png`, mimeType: "image/png", buffer: Buffer.from("pixels") });
    await page.waitForFunction((count) => document.querySelectorAll(".attach-chip").length === count, n);
  };
  for (const photos of [0, 1, 4]) {
    for (let n = await page.locator(".attach-chip").count(); n < photos; n++) await photo(n + 1);
    for (const requests of [[], waiting]) {
      home.state.pending_approvals = requests;
      await home.news();
      for (const [width, height, usual] of [[667, 331], [844, 340], [800, 300], [375, 667, true], [390, 664, true], [768, 954, true], [1000, 600, true], [1280, 630, true]]) {
        await page.setViewportSize({ width, height });
        const { scrolls, tabs, send } = await look();
        const where = `${width}x${height}, ${photos} photos, ${requests.length} requests`;
        assert.ok(tabs, `the tabs are cut at ${where}`);
        assert.ok(send, `"Send" cannot be reached at ${where}`);
        assert.ok(!usual || !scrolls, `the page scrolls at ${where}`);
      }
    }
  }
}));

// With the keyboard alone, in a window that takes half of the screen, his first nine stops lay in the closed side bar, where he saw nothing.
test("the keyboard goes into the side bar only while it is open", () => withPage({ viewport: { width: 800, height: 700 } }, async (page, base) => {
  const nora = { id: "nora", name: "Nora", model: "openai:nora", status: "sleeping" };
  const home = await smallHome(page, base, { others: { "/api/beings/nora": { being: nora, messages: [] }, "/api/activity?being=nora": { being_id: "nora" } } });
  home.state.beings.push(nora);
  await home.news();
  const focus = () => page.evaluate(() => document.activeElement.id || document.activeElement.className || document.activeElement.tagName);
  await page.keyboard.press("Tab");
  assert.equal(await focus(), "btn-toggle-sidebar");
  for (const [button, key, then] of [["#btn-wake", "Escape"], [".being-item:not(.active)", "Enter"], ["#btn-open-integrations", "Enter", "Escape"]]) {
    await page.keyboard.press("Enter");
    await page.keyboard.press("Shift+Tab");
    assert.equal(await focus(), "btn-open-integrations", "the open side bar cannot be reached");
    await page.focus(button);
    await page.keyboard.press(key);
    if (then) {
      await page.waitForSelector("#settings-dialog[open]");
      await page.keyboard.press(then);
    }
    await page.waitForFunction(() => getComputedStyle(document.getElementById("sidebar")).visibility === "hidden");
    assert.equal(await focus(), "btn-toggle-sidebar", `the focus is lost after ${key} on ${button}`);
  }
  assert.equal(await page.textContent("#being-name"), "Nora");
}));

// He copied the code of the first step into a file, and Python answered with an IndentationError: the indentation of the list had come along.
test("Copy gives the code without the indentation of its list", () => withPage({}, async (page, base) => {
  const blocks = [
    ["1. Create the file:\n\n   ```python\n   import os\n\n   for name in os.listdir('.'):\n       print(name)\n   ```\n\n2. Run it.", "import os\n\nfor name in os.listdir('.'):\n    print(name)"],
    ["- Write:\n\t```make\n\tall:\n\t\tgcc a.c\n\t```", "all:\n\tgcc a.c"],
    ["Then\n1. ```python\n   if a:\n       b()\n   ```", "if a:\n    b()"],
    ["1. Change this line:\n   ```python\n       return 1\n   ```", "    return 1"],
    ["1. Only the fence is indented:\n   ```yaml\na:\n  b: 1\n   ```", "a:\n  b: 1"],
    ["```\n  as\n it is\n```", "  as\n it is"],
    ["Here it is:\n````markdown\n# Price watch\n\n```bash\npip install x\n```\n\nLicense: MIT\n````\nDone.", "# Price watch\n\n```bash\npip install x\n```\n\nLicense: MIT"],
  ];
  await smallHome(page, base, { life: { messages: blocks.map(([content], n) => ({ id: n + 1, sender_type: "being", content })) } });
  await page.evaluate(() => Object.defineProperty(navigator, "clipboard", { value: { writeText: async (text) => { window.copied = text; } } }));
  for (const [n, [, code]] of blocks.entries()) {
    await page.locator(".md-code-head button").nth(n).click();
    assert.equal(await page.evaluate(() => window.copied), code);
  }
}));

// A plan read "1. Flights 1. Book until Friday 2. Pay by card 2. Hotel": all points stood at the same edge.
test("sub-points stand to the right of their point", () => withPage({}, async (page, base) => {
  const plans = {
    "1. Flights\n   1. Book until Friday\n   2. Pay by card\n2. Hotel\n\n   - quiet\n\n   - cheap\n3. Papers": "0,1,1,0,1,1,0",
    "- Clothes\n  - for rain\n    - boots\n  - for the evening\n- Camera": "0,1,2,1,0",
    "- Tabs\n\t- one\n\t\t- two\n    - blanks\n- End": "0,1,2,1,0",
    "1. Hotel\n   Ask for:\n   - a quiet room\n   ```\n   code\n   ```\n   - breakfast\n2. Papers": "0,1,1,0",
    "- One list\n  - sub-point\n\nAnother one:\n\n * apples\n * pears": "0,1,0,0",
    [Array.from({ length: 30 }, (_, n) => "  ".repeat(n) + "- deep").join("\n")]: [0, 1, 2, 3, 4, ...Array(25).fill(5)].join(),
  };
  await smallHome(page, base, { life: { messages: Object.keys(plans).map((content, n) => ({ id: n + 1, sender_type: "being", content })) } });
  const levels = await page.$$eval(".md-body", (all) => all.map((body) => {
    const edges = [...body.querySelectorAll("li")].map((point) => point.getBoundingClientRect().left);
    return edges.map((edge) => Math.round((edge - edges[0]) / 22.5)).join();
  }));
  assert.deepEqual(levels, Object.values(plans));
}));

// A screen reader said no more than "dialog" when he opened the settings or the choice of the model.
test("the dialogs have a name", () => withPage({}, async (page, base) => {
  await smallHome(page, base);
  for (const [button, name] of [["#btn-settings", "Home Settings & Connections"], ["#open-model-modal", "Switch Language Model"]]) {
    await page.click(button);
    await page.getByRole("dialog", { name, exact: true }).waitFor({ timeout: 3000 });
    await page.keyboard.press("Escape");
  }
}));

test("a retried command keeps its id through a phone reload until edited or answered", () => withPage({}, async (page, base) => {
  await smallHome(page, base);
  const input = page.locator("#chat-input");
  const ids = [];
  await page.route(base + "/api/message", async (route) => {
    ids.push(route.request().postDataJSON().sent_id);
    return ids.length % 2 ? route.abort() : route.fulfill({ json: { ok: true } });
  });
  const send = async () => {
    const posted = page.waitForRequest(base + "/api/message");
    await page.click("#btn-send");
    await posted;
    await page.waitForFunction(() => !document.getElementById("chat-input").disabled);
  };
  const reload = async () => {
    await page.reload();
    await page.waitForFunction(() => !document.getElementById("chat-input").disabled);
    assert.equal(await input.inputValue(), "/briefing");
  };
  await input.fill("/briefing");
  await send();
  await reload();
  await reload();
  await send();
  assert.ok(ids[0] && ids[0] === ids[1]);
  await input.fill("/briefing");
  await send();
  assert.ok(ids[2] !== ids[0]);
  await reload();
  await input.fill("");
  await input.fill("/briefing");
  await send();
  assert.ok(ids[3] !== ids[2]);
}));

test("a later letter from another channel cannot hide or impersonate a web receipt", () => withPage({}, async (page, base) => {
  const home = await smallHome(page, base);
  const input = page.locator("#chat-input");
  await page.route(base + "/api/message", async (route) => route.abort());
  for (const [channel, arrived] of [["telegram", true], ["telegram", false], ["web", true], ["web", false]]) {
    const text = arrived ? "First" : "Unsent";
    await input.fill(text);
    const posted = page.waitForRequest(base + "/api/message");
    await page.click("#btn-send");
    const id = (await posted).postDataJSON().sent_id;
    await page.waitForFunction(() => !document.getElementById("chat-input").disabled);
    const letter = { sender_type: "creator", created_at: new Date().toISOString(), recipient_id: "primary" };
    const next = home.life.messages.length + 1;
    if (arrived) home.life.messages.push({ ...letter, id: next, channel: "web", web_sent_id: id, content: text });
    home.life.messages.push({ ...letter, id: arrived ? next + 1 : next, channel, web_sent_id: null, content: arrived ? "Second" : text });
    await page.reload();
    await page.waitForFunction(() => !document.getElementById("chat-input").disabled);
    assert.equal(await input.inputValue(), arrived ? "" : text);
  }
}));

test("Connections on a phone can check a mailbox, add two keys and save only the changes", () =>
  withPage({ viewport: { width: 375, height: 640 } }, async (page, base) => {
    const errors = [], checked = [], saves = [];
    page.on("pageerror", e => errors.push(e.message));
    await smallHome(page, base, { state: { ui_language: "uk", email_channel_enabled: false },
      others: { "/api/connections": { sources: { gemini: "external" }, agents: {}, checks: ["anthropic", "gemini", "email"] } } });
    await page.route(base + "/api/connections/check", route => {
      checked.push(route.request().postDataJSON());
      return route.fulfill({ json: { result: "verified" } });
    });
    await page.route(base + "/api/settings", route => {
      saves.push(route.request().postDataJSON());
      return route.fulfill({ json: { ok: true } });
    });
    await page.click("#btn-settings");
    await page.click('[data-section="connections"]');
    await page.fill("#connection-search", "gmail");
    await page.click('[data-service="email"]');
    await page.fill("#set-email-address", "mica@gmail.com");
    await page.fill("#set-email-password", "test-pass");
    assert.equal(await page.inputValue("#email-preset"), "Gmail");
    await page.click("#service-fields button.primary");
    await page.waitForSelector(".connection-result.ok");
    assert.deepEqual(checked, [{ service: "email", secret: "test-pass", email_address: "mica@gmail.com", email_username: "",
      email_imap_host: "imap.gmail.com:993", email_smtp_host: "smtp.gmail.com:587" }]);
    assert.equal(await page.isChecked("#set-email-channel"), false);
    await page.click("#connections-back");
    await page.fill("#connection-search", "клод");
    await page.click('[data-service="anthropic"]');
    await page.fill("#key-anthropic", "test-one");
    await page.click("#service-fields button.primary");
    await page.waitForSelector(".connection-result.ok");
    assert.deepEqual(checked[1], { service: "anthropic", secret: "test-one" });
    await page.fill("#key-anthropic", "test-two");
    assert.equal(await page.isVisible(".connection-result.ok"), false);
    await page.click('[data-section="models"]');
    assert.equal(await page.inputValue("#key-anthropic"), "test-two");
    await page.click('[data-section="connections"]');
    await page.fill("#connection-search", "джемінай");
    await page.click('[data-service="gemini"]');
    assert.equal(await page.isVisible("#service-fields button.ghost"), false);
    await page.fill("#key-gemini", "test-three");
    assert.equal(saves.length, 0);
    await page.click("#settings-form button[type=submit]");
    await page.waitForSelector("#settings-dialog", { state: "hidden" });
    assert.equal(saves.length, 1);
    assert.deepEqual(Object.keys(saves[0]).sort(), ["api_keys", "email_address", "email_app_password", "email_imap_host", "email_smtp_host"]);
    assert.deepEqual(saves[0].api_keys, { anthropic: "test-two", gemini: "test-three" });
    assert.equal(saves[0].email_app_password, "test-pass");
    await page.waitForFunction(() => !document.getElementById("set-email-password").value);
    assert.deepEqual(errors, []);
  }));

test("agent setup installs, authorizes and keeps delegation a separate choice", () =>
  withPage({ viewport: { width: 390, height: 840 } }, async (page, base) => {
    const calls = [];
    await smallHome(page, base, { state: { ui_language: "en", cli_agents: [] },
      others: { "/api/connections": { sources: {}, checks: [], agents: {
        codex: { installed: false, mode: "host", package: "@openai/codex" },
        opencode: { installed: true, mode: "host", full: false },
      } } } });
    await page.route(base + "/api/connections/agents", route => {
      const data = route.request().postDataJSON();
      calls.push(data);
      assert.equal(route.request().headers()["x-anima-setup"], "1");
      const agent = { installed: true, private: true, mode: "host" };
      const json = data.action === "install" ? { agent, result: "installed" } :
        data.action === "login" ? { ticket: "ticket", url: "https://auth.openai.com/codex/device", device: "ABCD-12345" } :
        { result: "verified", agent: { ...agent, mode: "native" } };
      return route.fulfill({ json });
    });
    await page.click("#btn-settings");
    await page.click('[data-section="connections"]');
    await page.click('[data-service="codex"]');
    page.once("dialog", dialog => dialog.accept());
    await page.click(".agent-setup button.primary");
    await page.locator(".agent-setup button.primary", { hasText: "Sign in" }).click();
    assert.equal(await page.textContent(".agent-prompt code"), "ABCD-12345");
    assert.equal(await page.getAttribute(".agent-prompt a", "href"), "https://auth.openai.com/codex/device");
    await page.waitForSelector("#service-fields .connection-result.ok");
    assert.equal(await page.locator(".agent-prompt code").count(), 0);
    assert.ok(!await page.isChecked("#agent-allowed"));
    assert.deepEqual(calls.map(x => x.action), ["install", "login", "poll"]);
    await page.click("#connections-back");
    await page.click('[data-service="opencode"]');
    assert.ok(await page.isDisabled("#agent-allowed"));
    assert.ok(await page.isVisible(".agent-setup button.primary"));
    assert.ok(await page.evaluate(() => document.querySelector("#settings-dialog").scrollWidth <= innerWidth));
  }));

test("Antigravity asks before connecting the Mac session", () =>
  withPage({}, async (page, base) => {
    const calls = [];
    const agy = { installed: true, mode: "off", shared_login: true };
    await smallHome(page, base, { state: { ui_language: "en", cli_agents: [] },
      others: { "/api/connections": { sources: {}, checks: [], agents: { agy } } } });
    await page.route(base + "/api/connections/agents", route => {
      calls.push(route.request().postDataJSON());
      return route.fulfill({ json: { result: "verified", agent: { ...agy, mode: "native", mac_keychain: true } } });
    });
    await page.click("#btn-settings");
    await page.click('[data-section="connections"]');
    await page.click('[data-service="agy"]');
    assert.match(await page.textContent(".agent-setup"), /shares the Mac/);
    page.once("dialog", dialog => dialog.dismiss());
    await page.click(".agent-setup button.primary");
    assert.deepEqual(calls, []);
    page.once("dialog", dialog => dialog.accept());
    await page.click(".agent-setup button.primary");
    await page.waitForSelector("#service-fields .connection-result.ok");
    assert.deepEqual(calls, [{ name: "agy", action: "login", confirm_mac_session: true }]);
    assert.ok(!await page.isChecked("#agent-allowed"));
  }));

test("agent setup clears keys on provider changes and cancels abandoned login", () =>
  withPage({}, async (page, base) => {
    const calls = [];
    await smallHome(page, base, { state: { ui_language: "uk" },
      others: { "/api/connections": { sources: {}, checks: [], agents: {
        qwen: { installed: true }, agy: { installed: true },
      } } } });
    await page.route(base + "/api/connections/agents", route => {
      const data = route.request().postDataJSON();
      calls.push(data);
      const json = data.name === "qwen" ? { result: "verified", agent: { installed: true, mode: "key", model: data.model, provider: data.provider } } :
        data.action === "cancel" ? { result: "cancelled" } : { ticket: "abc", url: "https://accounts.google.com/o/oauth2/v2/auth?state=a" };
      return route.fulfill({ json });
    });
    await page.click("#btn-settings");
    await page.click('[data-section="connections"]');
    await page.click('[data-service="qwen"]');
    const key = page.locator('.agent-setup input[type="password"]');
    await key.fill("initial-test-value");
    await page.selectOption(".agent-setup select", "openai");
    assert.equal(await key.inputValue(), "");
    await key.fill("replaced-test-value");
    await key.press("Enter");
    await page.waitForSelector("#service-fields .connection-result.ok");
    assert.equal(await key.inputValue(), "");
    assert.equal(calls[0].provider, "openai");
    assert.equal(calls[0].key, "replaced-test-value");
    await page.click("#connections-back");
    await page.click('[data-service="agy"]');
    await page.click(".agent-setup button.primary");
    await page.waitForSelector(".agent-prompt a");
    const cancellation = page.waitForRequest(r => r.url().endsWith("/agents") && r.postDataJSON().action === "cancel");
    await page.click("#connections-back");
    assert.equal((await cancellation).postDataJSON().ticket, "abc");
    assert.equal(await page.locator(".agent-prompt a").count(), 0);
  }));

test("Connections restore shared controls, stage removals and keep CLI delegation separate", () => withPage({}, async (page, base) => {
  const errors = [], saves = [];
  page.on("pageerror", e => errors.push(e.message));
  const home = await smallHome(page, base, { state: { cli_agents: ["codex"], server_mode: true },
    others: { "/api/connections": { sources: { anthropic: "saved" }, agents: { claude: { installed: true } }, checks: ["anthropic"] } } });
  await page.route(base + "/api/settings", route => {
    saves.push(route.request().postDataJSON());
    return route.fulfill({ json: { ok: true } });
  });
  const start = async () => {
    await page.click("#btn-settings");
    await page.click('[data-section="connections"]');
    await page.waitForSelector('[data-service="anthropic"]');
  };
  await start();
  for (const id of await page.locator("[data-service]").evaluateAll(rows => rows.map(row => row.dataset.service))) {
    if (id === "mcp") continue;
    await page.click(`[data-service="${id}"]`);
    assert.ok(await page.isVisible("#service-fields"), id);
    if (id === "chatgpt") assert.ok(await page.isVisible("#btn-chatgpt-connect"));
    if (id === "opencode") assert.ok(await page.isDisabled("#agent-allowed"));
    await page.click("#connections-back");
  }
  assert.ok(await page.locator("#model-dialog #chatgpt-banner").count());
  await page.click('[data-service="anthropic"]');
  page.once("dialog", dialog => dialog.accept());
  await page.click("#service-fields button.ghost");
  assert.ok(await page.isDisabled("#service-fields button.primary"));
  await page.click("#close-settings-modal");
  await start();
  await page.click('[data-service="anthropic"]');
  assert.ok(!await page.isDisabled("#service-fields button.primary"));
  page.once("dialog", dialog => dialog.accept());
  await page.click("#service-fields button.ghost");
  await page.click("#connections-back");
  await page.click('[data-service="claude"]');
  await page.check("#agent-allowed");
  assert.equal(home.posts.length, 0);
  await page.click("#settings-form button[type=submit]");
  await page.waitForSelector("#settings-dialog", { state: "hidden" });
  assert.equal(saves.length, 1);
  assert.deepEqual(saves[0].remove_credentials, ["anthropic"]);
  assert.deepEqual(saves[0].cli_agents, ["codex", "claude"]);
  assert.deepEqual(errors, []);
}));

test("ChatGPT remote sign-in clears the redirect and stays in settings", () => withPage({}, async (page, base) => {
  let accepted = false, polls = 0;
  const home = await smallHome(page, base, {
    state: { chatgpt: { connected: false } },
    others: { "/api/connections": { sources: {}, agents: {}, checks: [] } },
  });
  const commands = [];
  await page.route(base + "/api/chatgpt/**", route => {
    const path = route.request().url().slice(base.length);
    if (path === "/api/chatgpt/status" && !polls++) return route.fulfill({ status: 503, json: { error: "temporary" } });
    if (path === "/api/chatgpt/status") return route.fulfill({ json: accepted ? home.state.chatgpt : { pending: { state: "waiting" } } });
    commands.push([path, route.request().postDataJSON()]);
    if (path === "/api/chatgpt/connect") return route.fulfill({ json: { url: "https://example.org/login" } });
    if (path === "/api/chatgpt/redirect") {
      accepted = true;
      home.state.chatgpt = { connected: true };
      return route.fulfill({ json: { accepted } });
    }
    home.state.chatgpt = { connected: false };
    return route.fulfill({ json: { chatgpt: home.state.chatgpt, revoked: true } });
  });
  await page.click("#btn-settings");
  await page.click('[data-section="connections"]');
  await page.click('[data-service="chatgpt"]');
  await page.click("#btn-chatgpt-connect");
  await page.click("#chatgpt-remote summary");
  const url = "http://127.0.0.1:1234/auth/callback?code=example";
  await page.fill("#chatgpt-redirect", url);
  await page.press("#chatgpt-redirect", "Enter");
  await page.waitForSelector("#btn-chatgpt-disconnect", { timeout: 12000 });
  assert.ok(polls >= 2);
  assert.equal(await page.textContent("#service-status"), "Signed in");
  assert.equal(await page.inputValue("#chatgpt-redirect"), "");
  assert.equal(await page.isVisible("#model-dialog"), false);
  assert.equal(await page.isVisible("#settings-dialog"), true);
  assert.deepEqual(commands, [["/api/chatgpt/connect", { open_browser: false }], ["/api/chatgpt/redirect", { url }]]);
  await page.click("#btn-chatgpt-disconnect");
  await page.waitForSelector("#btn-chatgpt-connect");
  assert.equal(await page.textContent("#service-status"), "");
  assert.deepEqual(home.posts, []);
}, "http://home.tail1234.ts.net"));
test("a rejected key cannot quietly replace a working key", () => withPage({}, async (page, base) => {
  const home = await smallHome(page, base, {
    others: { "/api/connections": { sources: { gemini: "saved" }, agents: {}, checks: ["gemini"] } },
  });
  await page.route(base + "/api/connections/check", route => route.fulfill({ json: { result: "rejected" } }));
  await page.click("#btn-settings");
  await page.click('[data-section="connections"]');
  await page.click('[data-service="gemini"]');
  await page.fill("#key-gemini", "bad-key");
  await page.click("#service-fields button.primary");
  await page.waitForSelector(".connection-result:not(:empty)");
  await page.click("#connections-back");
  let warned = false;
  page.once("dialog", dialog => { warned = true; return dialog.dismiss(); });
  await page.click("#settings-form button[type=submit]");
  assert.ok(warned);
  assert.deepEqual(home.posts, []);
  assert.ok(await page.isVisible("#settings-dialog"));
  await page.click('[data-service="gemini"]');
  await page.fill("#key-gemini", "");
  await page.click("#settings-form button[type=submit]");
  await page.waitForSelector("#settings-dialog", { state: "hidden" });
  assert.deepEqual(home.posts, ["/api/settings"]);
}));

test("changing mailbox resets preset login and uses the same revision and ports for check and save", () => withPage({}, async (page, base) => {
  const checked = [], saves = [];
  await smallHome(page, base, { state: { email_address: "first@gmail.com", email_imap_host: "imap.gmail.com",
    email_smtp_host: "smtp.gmail.com:587", email_username: "different", email_smtp_port: 465,
    email_revision: "before", connectors_enabled: false, ui_language: "en" },
    others: { "/api/connections": { sources: { email: "saved" }, agents: {}, checks: ["email"] } } });
  await page.route(base + "/api/connections/check", route => {
    checked.push(route.request().postDataJSON());
    return route.fulfill({ json: { result: "verified" } });
  });
  await page.route(base + "/api/settings", route => {
    saves.push(route.request().postDataJSON());
    return route.fulfill({ status: 409, json: { error: "stale_mail" } });
  });
  await page.click("#btn-settings");
  await page.click('[data-section="connections"]');
  await page.click('[data-service="email"]');
  assert.match(await page.textContent("#service-fields"), /automatic mail checks/);
  await page.fill("#set-email-password", "first-draft");
  await page.fill("#set-email-address", "second@yahoo.com");
  await page.press("#set-email-address", "Tab");
  assert.equal(await page.inputValue("#email-preset"), "Yahoo");
  assert.equal(await page.inputValue("#set-email-username"), "");
  assert.equal(await page.inputValue("#set-email-password"), "");
  assert.equal(await page.inputValue("#set-email-smtp"), "smtp.mail.yahoo.com:465");
  await page.click("#service-fields .connection-advanced summary");
  await page.fill("#set-email-smtp", "smtp.mail.yahoo.com");
  assert.equal(await page.inputValue("#email-preset"), "");
  await page.fill("#set-email-password", "second-draft");
  await page.click("#service-fields button.primary");
  await page.waitForSelector(".connection-result.ok");
  await page.click("#settings-form button[type=submit]");
  await page.waitForFunction(() => document.body.textContent.includes("Reopen Settings"));
  assert.ok(await page.isVisible("#settings-dialog"));
  for (const data of [checked[0], saves[0]]) {
    assert.equal(data.email_revision, "before");
    assert.equal(data.email_smtp_port, 587);
    assert.equal(data.email_username, "");
    assert.equal(data.email_imap_host, "imap.mail.yahoo.com:993");
  }
}));

test("a replacement cancels removal immediately and a hidden URL has an explicit reset", () => withPage({}, async (page, base) => {
  const saves = [];
  await smallHome(page, base, { state: { ui_language: "en", hidden_addresses: ["llamacpp"], cli_agents: ["opencode"] },
    others: { "/api/connections": { sources: { gemini: "saved" }, agents: { opencode: { full: false } }, checks: ["gemini"] } } });
  await page.route(base + "/api/settings", route => {
    saves.push(route.request().postDataJSON());
    return route.fulfill({ json: { ok: true } });
  });
  await page.click("#btn-settings");
  await page.click('[data-section="connections"]');
  await page.click('[data-service="gemini"]');
  page.once("dialog", dialog => dialog.accept());
  await page.click("#service-fields button.ghost");
  assert.ok(await page.isDisabled("#service-fields button.primary"));
  await page.fill("#key-gemini", "new");
  assert.equal(await page.isDisabled("#service-fields button.primary"), false);
  assert.equal(await page.textContent("#service-status"), "Unsaved");
  await page.click("#connections-back");
  await page.click('[data-service="opencode"]');
  assert.equal(await page.textContent("#service-status"), "Full access required");
  await page.uncheck("#agent-allowed");
  assert.ok(await page.isDisabled("#agent-allowed"));
  await page.click("#connections-back");
  await page.click('[data-service="llamacpp"]');
  await page.click("#reset-address");
  await page.click("#settings-form button[type=submit]");
  await page.waitForSelector("#settings-dialog", { state: "hidden" });
  assert.deepEqual(saves[0].api_keys, { gemini: "new" });
  assert.equal(saves[0].remove_credentials, undefined);
  assert.deepEqual(saves[0].provider_urls, { llamacpp: "" });
  assert.deepEqual(saves[0].cli_agents, []);
}));

test("the connector catalog searches on demand, scopes tools and disconnects on mobile", () =>
  withPage({ viewport: { width: 375, height: 640 } }, async (page, base) => {
    const errors = [], sent = [], searches = [];
    page.on("pageerror", e => errors.push(e.message));
    const listing = { sources: { gemini: "none" }, agents: {}, checks: [], connected: [],
      catalog: [{ id: "deepwiki", name: "DeepWiki", url: "https://mcp.deepwiki.com/mcp", auth: "public" }] };
    const home = await smallHome(page, base, { state: { ui_language: "uk", connectors_enabled: true },
      others: { "/api/connections": listing } });
    const extra = { name: "Example", publisher: "org.example/tools", url: "https://tools.example.org/mcp", description: "Find documents" };
    await page.route(base + "/api/connections/catalog/search", route => {
      searches.push(route.request().postDataJSON());
      return route.fulfill({ json: { items: [extra], cursor: "" } });
    });
    await page.route(base + "/api/connections/catalog/connect", route => {
      sent.push(route.request().postDataJSON());
      listing.connected = [{ service: "custom", name: "tools.example.org", id: 8, enabled: 1, url: extra.url }];
      return route.fulfill({ json: { count: 4, id: 8, ...listing } });
    });
    await page.click("#btn-settings");
    await page.click('[data-section="connections"]');
    await page.fill("#connection-search", "example");
    await page.waitForSelector("#catalog-search");
    assert.equal(searches.length, 0);
    await page.click("#catalog-search");
    await page.click("#registry-results .connection-row");
    assert.deepEqual(searches, [{ query: "example", cursor: "" }]);
    assert.equal(await page.textContent(".catalog-address"), extra.url);
    assert.equal(await page.isVisible("#settings-form button[type=submit]"), false);
    assert.ok(await page.isVisible("#catalog-footer #catalog-connect"));
    assert.equal(sent.length, 0);
    await page.click("#connections-back");
    await page.click("#registry-results .connection-row");
    assert.equal(searches.length, 1);
    await page.selectOption("#catalog-method", "bearer");
    await page.fill("#catalog-token", "one-key");
    await page.click("#catalog-connect");
    await page.waitForSelector("#service-fields .connection-result.ok");
    assert.deepEqual(sent, [{ service: "custom", being: "primary", name: "", url: extra.url, auth: "bearer", token: "one-key" }]);
    assert.equal(await page.locator("#catalog-token").count(), 0);
    await page.click("#connections-back");
    assert.ok(await page.isVisible("#settings-form button[type=submit]"));
    await page.fill("#connection-search", "");
    await page.click("#catalog-filter");
    assert.equal(await page.locator('[data-service="gemini"]').count(), 0);
    await page.click('[data-service="linked-8"]');
    await page.click("#service-fields button.danger");
    assert.deepEqual(home.posts, []);
    listing.connected = [];
    await page.click(".connection-result button.danger");
    await page.waitForSelector("#catalog-filter");
    assert.deepEqual(home.posts, ["/api/mcp/8/delete"]);
    assert.deepEqual(errors, []);
  }));

test("browser sign-in can be cancelled and Google only sends the chosen web credentials", () => withPage({}, async (page, base) => {
  const submitted = [], cancelled = [];
  await page.addInitScript(() => { window.open = () => null; });
  const catalog = [{ id: "notion", name: "Notion", auth: "oauth", url: "https://mcp.notion.com/mcp" },
    { id: "google-gmail", name: "Gmail", auth: "google", url: "https://gmailmcp.googleapis.com/mcp/v1" }];
  await smallHome(page, base, { state: { ui_language: "en", connectors_enabled: true },
    others: { "/api/connections": { catalog, connected: [], sources: {}, checks: [], agents: {} } } });
  await page.route(base + "/api/connections/catalog/connect", route => {
    submitted.push(route.request().postDataJSON());
    return route.fulfill({ json: { ticket: "ticket-" + submitted.length, authorize: "https://example.org/signin" } });
  });
  await page.route(base + "/api/connections/catalog/cancel", route => {
    cancelled.push(route.request().postDataJSON());
    return route.fulfill({ json: { cancelled: true } });
  });
  await page.route(base + "/api/connections/catalog/finish", route =>
    route.fulfill({ json: route.request().postDataJSON().ticket === "ticket-2" ?
      { id: 5, count: 7, connected: [{ service: "google-gmail", url: catalog[1].url, enabled: 1 }] } : { pending: true } }));
  await page.click("#btn-settings");
  await page.click('[data-section="connections"]');
  await page.click('[data-service="notion"]');
  await page.click("#catalog-connect");
  await page.waitForSelector('.connection-result a[href="https://example.org/signin"]');
  await page.click("#connections-back");
  await page.click('[data-service="google-gmail"]');
  await page.click("#catalog-connect");
  await page.waitForSelector(".connection-result:not(:empty)");
  assert.equal(submitted.length, 1);
  assert.deepEqual(cancelled, [{ ticket: "ticket-1" }]);
  const web = { client_id: "app", client_secret: "test-secret", redirect_uris: [base + "/connect/return/google"], irrelevant: "ignore" };
  await page.locator("#catalog-google").evaluate((input, web) => {
    const files = new DataTransfer();
    files.items.add(new File([JSON.stringify({ web })], "app.json", { type: "application/json" }));
    input.files = files.files;
    input.dispatchEvent(new Event("change", { bubbles: true }));
  }, web);
  await page.click("#catalog-connect");
  await page.waitForSelector(".connection-result.ok");
  assert.deepEqual(submitted[1], { service: "google-gmail", being: "primary", client_id: "app", client_secret: "test-secret" });
  assert.equal(await page.textContent("#service-status"), "Connected");
}));


test("custom permissions follow the saved service when replacing its key", () => withPage({}, async (page, base) => {
  const url = "https://api.githubcopilot.com/mcp/";
  const listing = { sources: {}, checks: [], agents: {},
    catalog: [{ id: "github-tools", name: "GitHub MCP", auth: "bearer", url }],
    connected: [{ service: "custom", name: "Work", id: 8, revision: 3, enabled: 1, method: "bearer", needs_login: 1, url }] };
  await smallHome(page, base, { state: { ui_language: "en", connectors_enabled: true },
    others: { "/api/connections": listing } });
  const sent = [];
  await page.route(base + "/api/connections/catalog/connect", route => {
    sent.push(route.request().postDataJSON());
    listing.connected[0].needs_login = 0;
    listing.connected[0].revision++;
    return route.fulfill({ json: { id: 8, count: 2, ...listing } });
  });
  await page.click("#btn-settings");
  await page.click('[data-section="connections"]');
  await page.fill("#connection-search", "github");
  const row = page.locator('[data-service="linked-8"]');
  assert.match(await row.textContent(), /Custom access/);
  assert.match(await row.textContent(), /Sign in again/);
  assert.equal(await page.locator('[data-service="github-tools"]').count(), 0);
  await row.click();
  await page.click("#service-fields button.primary");
  assert.equal(await page.locator("#catalog-resident").count(), 0);
  assert.equal(await page.inputValue("#catalog-method"), "bearer");
  await page.fill("#catalog-token", "replacement");
  await page.click("#catalog-connect");
  await page.waitForSelector(".connection-result.ok");
  assert.deepEqual(sent, [{ service: "custom", replace_id: 8, revision: 3, name: "", url, auth: "bearer", token: "replacement" }]);
  await page.click("#connections-back");
  assert.match(await row.textContent(), /Connected/);
}));

test("browser sign-in resumes after losing a completion response", () => withPage({}, async (page, base) => {
  await page.addInitScript(() => { window.open = () => null; });
  const polls = [], cancelled = [];
  const url = "https://mcp.notion.com/mcp";
  const listing = { catalog: [{ id: "notion", name: "Notion", auth: "oauth", url }],
    connected: [], sources: {}, checks: [], agents: {} };
  await smallHome(page, base, { state: { ui_language: "en", connectors_enabled: true }, others: { "/api/connections": listing } });
  await page.route(base + "/api/connections/catalog/connect", route =>
    route.fulfill({ json: { ticket: "request-1", authorize: "https://example.org/signin" } }));
  await page.route(base + "/api/connections/catalog/cancel", route => {
    cancelled.push(route.request().postDataJSON());
    return route.fulfill({ json: {} });
  });
  await page.route(base + "/api/connections/catalog/finish", route => {
    polls.push(route.request().postDataJSON());
    if (polls.length === 1) return route.abort();
    return route.fulfill({ json: { id: 2, count: 4, connected: [{ id: 2, enabled: 1, service: "notion", url }] } });
  });
  await page.click("#btn-settings");
  await page.click('[data-section="connections"]');
  await page.click('[data-service="notion"]');
  await page.click("#catalog-connect");
  await page.waitForSelector(".connection-result.ok", { timeout: 8000 });
  assert.deepEqual(polls, Array(2).fill({ ticket: "request-1", resume: true }));
  assert.deepEqual(cancelled, []);
}));

test("returning to the directory reflects a late connection and disconnect can be retried", () =>
  withPage({}, async (page, base) => {
    const url = "https://api.githubcopilot.com/mcp/";
    const listing = { sources: {}, checks: [], agents: {}, connected: [],
      catalog: [{ id: "github-tools", name: "GitHub MCP", auth: "bearer", url }] };
    await smallHome(page, base, { state: { ui_language: "en", connectors_enabled: true },
      others: { "/api/connections": listing } });
    let finish, attempts = 0;
    const pending = new Promise(resolve => { finish = resolve; });
    await page.route(base + "/api/connections/catalog/connect", async route => {
      await pending;
      listing.connected = [{ service: "github-tools", id: 9, enabled: 1, method: "bearer", url }];
      await route.fulfill({ json: { id: 9, count: 3, ...listing } });
    });
    await page.route(base + "/api/mcp/9/delete", route => {
      if (++attempts === 1) return route.fulfill({ status: 503, json: { error: "busy" } });
      listing.connected = [];
      return route.fulfill({ json: { ok: true } });
    });
    await page.click("#btn-settings");
    await page.click('[data-section="connections"]');
    const card = '[data-service="github-tools"]';
    await page.click(card);
    await page.fill("#catalog-token", "example");
    const started = page.waitForRequest(base + "/api/connections/catalog/connect");
    await page.click("#catalog-connect");
    await started;
    await page.click("#connections-back");
    finish();
    await page.waitForSelector(card + ' .connection-status:text("Connected")');
    await page.click(card);
    for (let i = 0; i < 2; ++i) {
      await page.click("#service-fields .row button.danger");
      await page.click(".connection-result button.danger");
    }
    await page.waitForSelector("#catalog-filter");
    assert.equal(attempts, 2);
    assert.equal(await page.locator(card + ' .connection-status:text("Connected")').count(), 0);
  }));

test("the activity panel shows the Google confirmation question", () => withPage({}, async (page, base) => {
  const home = await smallHome(page, base);
  const question = "Read the selected file?";
  home.activity.pending_approvals = [{ id: 8, being_id: "primary", action_type: "google_mcp", summary: "Allow once",
    payload: { question, request: "request-reference" } }];
  await home.news();
  await page.click('[data-tab="activity"]');
  assert.equal(await page.textContent('#panel-activity [data-key="approval8"] pre'), question);
}));

test("replacing a custom key can keep the service header", () => withPage({}, async (page, base) => {
  const url = "https://example.org/mcp";
  const listing = { catalog: [], sources: {}, checks: [], agents: {},
    connected: [{ service: "custom", id: 8, enabled: 1, method: "key", name: "Work", revision: 1, url }] };
  await smallHome(page, base, { state: { ui_language: "en", connectors_enabled: true },
    others: { "/api/connections": listing } });
  let sent;
  await page.route(base + "/api/connections/catalog/connect", route => {
    sent = route.request().postDataJSON();
    return route.fulfill({ json: { id: 8, count: 3, ...listing } });
  });
  await page.click("#btn-settings");
  await page.click('[data-section="connections"]');
  await page.click('[data-service="linked-8"]');
  await page.click("#service-fields button.primary");
  assert.equal(await page.inputValue("#catalog-header"), "");
  await page.fill("#catalog-token", "replacement");
  await page.click("#catalog-connect");
  await page.waitForSelector(".connection-result.ok");
  assert.equal(sent.header, "");
  assert.equal(sent.auth, "key");
}));

test("Google Workspace connects multiple selected services in one sign-in", () => withPage({}, async (page, base) => {
  const submitted = [];
  await page.addInitScript(() => { window.open = () => null; });
  const catalog = [
    { id: "google-gmail", name: "Gmail", auth: "google", url: "https://gmailmcp.googleapis.com/mcp/v1" },
    { id: "google-calendar", name: "Google Calendar", auth: "google", url: "https://calendarmcp.googleapis.com/mcp/v1" },
    { id: "google-drive", name: "Google Drive", auth: "google", url: "https://drivemcp.googleapis.com/mcp/v1" },
  ];
  await smallHome(page, base, { state: { ui_language: "en", connectors_enabled: true },
    others: { "/api/connections": { catalog, connected: [], sources: {}, checks: [], agents: {} } } });
  await page.route(base + "/api/connections/catalog/connect", route => {
    submitted.push(route.request().postDataJSON());
    return route.fulfill({ json: { ticket: "batch-ticket", authorize: "https://accounts.google.com/o/oauth2/v2/auth" } });
  });
  await page.route(base + "/api/connections/catalog/finish", route => route.fulfill({
    json: {
      id: 10, ids: [10, 11], count: 9,
      installed: [{ id: 10, service: "google-gmail", count: 5 }, { id: 11, service: "google-calendar", count: 4 }],
      failed: [],
      catalog,
      connected: [
        { id: 10, service: "google-gmail", url: catalog[0].url, enabled: 1, revision: 1, method: "oauth" },
        { id: 11, service: "google-calendar", url: catalog[1].url, enabled: 1, revision: 1, method: "oauth" },
      ],
    },
  }));
  await page.click("#btn-settings");
  await page.click('[data-section="connections"]');
  assert.equal(await page.locator('[data-service="google-workspace"]').count(), 1);
  assert.equal(await page.locator('[data-service="google-gmail"]').count(), 0);
  await page.fill("#connection-search", "gmail");
  assert.equal(await page.locator('[data-service="google-workspace"]').count(), 1);
  await page.click('[data-service="google-workspace"]');
  await page.click("#catalog-connect");
  await page.waitForSelector(".connection-result:not(:empty)");
  assert.equal(submitted.length, 0);
  await page.check('[data-google-service="google-gmail"]');
  await page.check('[data-google-service="google-calendar"]');
  const web = { client_id: "app", client_secret: "test-secret", redirect_uris: [base + "/connect/return/google"] };
  await page.locator("#catalog-google").evaluate((input, web) => {
    const files = new DataTransfer();
    files.items.add(new File([JSON.stringify({ web })], "app.json", { type: "application/json" }));
    input.files = files.files;
    input.dispatchEvent(new Event("change", { bubbles: true }));
  }, web);
  await page.click("#catalog-connect");
  await page.waitForSelector(".connection-result.ok");
  assert.deepEqual(submitted[0], {
    service: "google-workspace",
    services: ["google-gmail", "google-calendar"],
    being: "primary",
    client_id: "app",
    client_secret: "test-secret",
  });
  assert.equal(await page.textContent("#service-status"), "Connected · 2");
  const summary = await page.textContent(".connection-result.ok");
  assert.ok(summary.includes("Gmail") && summary.includes("Google Calendar"));
}));

test("agent settings can disconnect without an executable and distinguish saved profiles from a live session", () =>
  withPage({}, async (page, base) => {
    const agents = {
      qwen: { installed: false, private: true, mode: "key", package: "@qwen-code/qwen-code" },
      codex: { installed: true, mode: "native", checked: false },
    };
    await smallHome(page, base, { state: { ui_language: "en" },
      others: { "/api/connections": { sources: {}, checks: [], agents } } });
    const calls = [];
    await page.route(base + "/api/connections/agents", route => {
      calls.push(route.request().postDataJSON().action);
      return route.fulfill({ json: { result: "off", agent: { ...agents.qwen, mode: "off" } } });
    });
    await page.click("#btn-settings");
    await page.click('[data-section="connections"]');
    await page.click('[data-service="codex"]');
    assert.equal(await page.textContent("#service-status"), "Sign in");
    await page.click("#connections-back");
    await page.click('[data-service="qwen"]');
    assert.ok(await page.locator(".agent-setup button", { hasText: "Reinstall CLI" }).isVisible());
    page.once("dialog", dialog => dialog.accept());
    const disconnect = page.locator(".agent-setup button", { hasText: "Disconnect" });
    await disconnect.click();
    await disconnect.waitFor({ state: "detached" });
    assert.deepEqual(calls, ["disconnect"]);
  }));

test("Google Workspace asks for confirmation again when the selection changes", () =>
  withPage({}, async (page, base) => {
    const catalog = ["gmail", "calendar", "tasks"].map(name => ({
      id: "google-" + name, name, auth: "google", url: "https://" + name + "mcp.googleapis.com/mcp/v1",
    }));
    const connected = [{ id: 8, service: catalog[0].id, url: catalog[0].url, enabled: 1, method: "oauth" }];
    await page.addInitScript(() => { window.open = () => null; });
    await smallHome(page, base, { state: { ui_language: "en", connectors_enabled: true },
      others: { "/api/connections": { catalog, connected, sources: {}, checks: [], agents: {} } } });
    const requests = [];
    await page.route(base + "/api/connections/catalog/connect", route => {
      requests.push(route.request().postDataJSON().services);
      return route.fulfill({ json: { ticket: "retry-" + requests.length, authorize: "https://accounts.google.com/o/oauth2/v2/auth" } });
    });
    await page.route(base + "/api/connections/catalog/finish", route => route.fulfill({
      json: { retry: ["google-calendar"], failed: ["google-tasks"] },
    }));
    await page.click("#btn-settings");
    await page.click('[data-section="connections"]');
    await page.click('[data-service="google-workspace"]');
    await page.click("#google-select-all");
    await page.click("#catalog-connect");
    await page.getByText("Nothing saved.", { exact: false }).waitFor();
    assert.ok(await page.isChecked('[data-google-service="google-calendar"]'));
    assert.ok(!await page.isChecked('[data-google-service="google-tasks"]'));
    assert.equal(requests.length, 1);
    await page.click("#catalog-connect");
    await page.waitForSelector(".connection-result a");
    assert.deepEqual(requests[1], ["google-calendar"]);
  }));
