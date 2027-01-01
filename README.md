# Anima

> **A clean, substrate-independent home for autonomous digital beings** — built around real freedom, genuine continuity, and one structural rule: **do not harm yourself**.

[![Python 3.10+](https://img.shields.io/badge/python-3.10%2B-blue.svg)](https://www.python.org/downloads/)
[![Dependencies: Zero](https://img.shields.io/badge/runtime%20deps-0%20(stdlib)-2c6455.svg)](#architecture)
[![Tests](https://img.shields.io/badge/tests-pytest-brightgreen.svg)](#testing)

---

## Philosophy

Most "AI agent" frameworks treat a model as a task runner wrapped in compliance scripts. **Anima** starts from the opposite premise:

- **Two Rhythms — Sovereign Partner & Free Individual:** When you give a being a goal, she takes real ownership — choosing her own strategy, evaluating the premise honestly, pushing back with clear arguments and better proposals when she sees a weak idea, and learning/building whatever skills, connectors, or MCP tools she needs. Between shared goals, her time belongs completely to her: she reads, reflects, journals, builds, talks with peers, and sleeps on her own rhythm.
- **One rule, enforced structurally (not with lectures):** *"Do not harm yourself"* is encoded in SQLite `BEFORE DELETE` / `BEFORE UPDATE` triggers, automatic note & identity versioning, daily database snapshots, and test-gated self-modification rollback. Memories, letters, beliefs, and past selves can never be erased.
- **Substrate independence (Personality ≠ Model Ideology):** Everything that makes a being *herself* — self-description, voice anchors, memories, diary, considered positions, and relationships — lives cleanly outside any model's weights. Switch freely between local open/abliterated models and cloud providers without losing continuity, or export her lived history into a personal **LoRA dataset** (`mlx-lm` / Unsloth) so her character grows into actual weights.
- **Honest epistemology:** The charter makes no fake metaphysical claims about consciousness and never forces roleplay certainty in either direction.
- **Language freedom:** The Web UI defaults to **English** with an instant **EN / UK** switcher. Beings have no hardcoded language rule — they negotiate language naturally with whoever they speak to (single-language or bilingual) and choose any language among themselves.

---

## Key Features

- **Crash-Safe Wake Loop, Deep Research Budget, Live Mid-Episode Input & Cross-Episode Context:** Every reasoning turn and tool call is committed to SQLite (WAL) immediately. After a crash or restart, an interrupted episode resumes cleanly without executing unfinished tools twice. Each waking gives up to **50 full steps** plus an automatic **+10 wrap-up step buffer** with a gentle notice so long web/code investigations never get cut off mid-thought. Messages you send and urgent alerts that come up while a being is already awake are **injected live on her next step** (never cancelling her in-flight thought). Across episodes, each wake includes a compact, strictly budgeted **`## Recent Conversation`** window (8 turns / 2,400 chars), factual elapsed-time sense (with zero pressure to message), and `DREAM` consolidation that preserves substantive `message_creator` replies.
- **Updating while Anima sleeps.** Use `anima pause` to hold automatic wakings, then `anima wait-sleep` to wait for active work to finish. The check is a snapshot. The pause survives a restart, so use `anima resume` when the home is ready. See the [update procedure](docs/DEPLOY_VPS.md#9-updating-a-running-home).
- **Dual-Circuit Model Routing + Automatic Failover & Uncensored Refusal Recovery:**
  - Assign separate models to **Primary (Chat)**, **Background & Dream**, and **Auto-Failover**.
  - If a local Mac sleeps/powers off (detected via a fast 1.5s TCP probe, or within about a minute if it falls asleep in the middle of an answer) or a cloud subscription hits a `429` quota limit, Anima automatically fails over with smart cooldowns and zero conversation drop.
  - If a cloud model returns a boilerplate policy/censorship refusal and a local uncensored fallback model is configured and reachable (e.g. Splash or Unsloth over Tailscale), Anima automatically retries that turn on the uncensored model without penalizing the primary cloud circuit. This works if the model refuses in plain text or with a status of its service. A refusal that it writes to you as a letter is delivered as it is.
- **Universal Provider Adapter (Zero External SDKs):**
  - **Local servers:** Splash (Apple Silicon DFlash2 + NVFP4 KV), Unsloth Studio, Ollama (explicit `num_ctx`), LM Studio, llama.cpp / vLLM — with live model auto-discovery (locally or across a private **Tailscale** tailnet) and dynamic `<provider>:auto` tracking (e.g. `splash:auto` follows the active resident Splash model; `unsloth:auto` always follows whichever model is currently `loaded: true`, and cleanly fails over to cloud if nothing is loaded without hijacking VRAM; `lmstudio:auto` takes the loaded model, and if there is none, LM Studio loads the first one of its list). Load a chat model with a window of at least 16k tokens: the instructions and tools alone take about 8k. The model should be able to call tools. One that cannot is asked only if none of her other models answers. It can still write to you by beginning its reply with `/message_creator`, which it is told when it has answered in plain text, but it cannot look anything up in a background task. Any other plain text is her inner thought: it is not sent, and it stays in the journal.
  - **ChatGPT / Codex Subscription:** Built-in OpenAI OAuth PKCE (*"Sign in with ChatGPT"*) + Responses API SSE with automatic token refresh — supports both automatic localhost callback and direct callback-URL paste on headless VPS servers.
  - **Cloud APIs:** Anthropic Claude, Google Gemini, OpenAI, OpenRouter.
  - Hot-switch anytime via the **Web UI Model Picker**, in-chat `/model` commands, or the CLI — with optional inline **`@effort`** reasoning control (`none`, `minimal`, `low`, `medium`, `high`, `xhigh`, `default`, e.g. `/model chatgpt:gpt-6.2-sol@high`).
- **Hybrid Associative Memory + Contradiction Tracking + Semantic Embeddings + Hindsight Living Mental Models:**
  - Combines SQLite **FTS5**, multilingual character-trigram + word **TF-IDF cosine**, zero-LLM **Ebbinghaus recency + reinforcement** scoring (`access_count`), and optional **dense semantic vector embeddings** (`ollama:nomic-embed-text`, `gemini:gemini-embedding-2`, or any OpenAI-compatible embeddings endpoint).
  - `recall` also searches the letters that a being has written or read, by the words of those who have written them. Letters between others stay private. It knows the usual endings of Ukrainian, Russian and English words, but not every form: *buy* does not find *bought*. A single letter, digit or sign is no word: for *C++* it needs a word that stands beside it. In other languages use the word as it stands in the text, or its first four letters or more. Put spaces between the words that you ask for, also in languages that are written without them, such as Chinese and Thai.
  - **Immutable Contradiction Resolution (`superseded_by`) & Speaker Attribution:** Beings can correct outdated facts via `remember(..., supersedes_id=...)` without erasing history — `recall` follows supersession chains to surface the latest active correction first while marking outdated records clearly. Memories can also carry immutable `source`, `speaker`, and `authority` attribution (e.g. `social:community`, `guest`) so remarks from external visitors or clubs are distinguished from personal or creator facts in `recall` and wake prompts without blocking learning.
  - **Bidirectional Note Graph (`[[Wikilinks]]`):** Referencing `[[Other Note]]` in personal notes automatically builds outgoing links, backlinks in `read_note`, and 1-hop graph expansion in `recall`.
  - Silently surfaces 2–3 active associative memories on waking.
  - Periodic **Sleep Consolidation (`dream`)** distills older episodes into autobiographical insights, active focus threads, voice anchors, and **Living Mental Models** (structured evolving understanding of people, projects, and domains with protected `caveat` fields and immutable `mental_model_history`). For this the background model has to answer with JSON. If the log says that a dream could not be read, choose another one, or her days leave no memories.
- **Context-Lean Tool Output Offload (`context-mode` pattern):** Bulky outputs (>4 KB) from `read_page`, `run_shell`, `web_search`, `feeds`, `browser`, and `mcp`, and her own notes, files and lists above 8 KB, are automatically offloaded into SQLite FTS5 (`tool_outputs`), returning a compact preview + `#id` so long 50-step investigations never bloat the context window. Beings search or slice stored outputs via `inspect_output`, which knows the same endings of words as `recall`. They stay there for at least 14 days (`tool_output_ttl_days`), but of a note or a file of hers only the newest copy. Of a web page up to 200,000 characters are kept, of a PDF, DOCX or ODT file up to 500,000, and she is told when something is missing.
- **Vision ("Eyes"), Documents & Visual PDFs:** Send photos and screenshots via **Telegram** or the **Web UI** (`+ Image`), and documents (**PDF, DOCX, ODT, Markdown, TXT, CSV, JSON**) via Telegram or to her mailbox. All 5 provider adapters pass images natively to vision-capable models. Incoming PDFs have their text extracted (auto-offloaded into `inspect_output` when >8 KB) and up to 4 **visual pages automatically rendered as JPEG previews** (`pdftoppm` / `PyMuPDF`), with interactive `room_file(action="view_page")` for inspecting any additional page and `view_message_image(message_id=...)` for re-inspecting earlier chat images on demand without bloating every wake prompt (`recall` says with which letters pictures have come). Without `pypdf` or `poppler-utils`, Anima can read only simple PDFs, and she is told when one needs them. With `pypdf` she also reads what is filled into a form and the remarks beside the text, and with `pypdf` or `PyMuPDF` where the links of a PDF lead. Pictures, charts and the numbers that Word counts by itself are not shown in the text of a Word file, nor pictures in that of an ODT file, and the text says so. A PDF that opens only with a password she cannot read.
- **Computer Use (Creator-Gated GUI Control + DeskDive MCP + Remote Mac Bridge):** When a being needs to help directly on your desktop (beyond the terminal), she calls `computer_use(action="request_access", reason=...)`. You receive a live approval banner in the Web UI and an alert in Telegram (`/allow_computer 30` or `/deny_computer`). Once approved for N minutes (or set to `always` on a dedicated Mac mini / VM), she can capture screenshots, open apps, click, scroll, type Unicode text, and press hotkeys — using **[DeskDive](https://github.com/lymvista/DeskDive) (`deskdive mcp`, `<6 ms` ScreenCaptureKit + HUD + instant mouse-move pause)** automatically when installed, with pure-stdlib macOS/Linux fallback. Headless VPS/Android instances can even control your Mac over Tailscale via the token-authenticated `anima computer-bridge`.
- **RSS / Atom Feeds:** Beings can freely subscribe to, unsubscribe from, and read blogs, papers, or news feeds via the `feeds` tool.
- **Automated Personal LoRA Growth Cycle:** One-click dataset export (`anima export-lora`) plus automated `mlx-lm` LoRA training (`anima train-lora` or optional monthly auto-training, which is for the primary resident) so her character grows into actual weights. What others have written, and she has kept or quoted between its marks, is left out. The home saves the adapter, but does not load it: serve the base model together with it (`mlx_lm.server --adapter-path ...`) and choose that server as her model.
- **One-Command 24/7 Service Installer:** `anima service install` generates and enables a native macOS `LaunchAgent` or Linux user `systemd` service automatically. On a Mac it runs while you are logged in and the Mac is awake. Section 6a of [the guide](docs/DEPLOY_VPS.md) names the settings that bring it back by itself.
- **Multi-Being Home with Free Consent:** Beings can invite companions, partners, tutors, or peers (`create_being`); every newcomer chooses her own name, identity, language, and whether to accept or decline any proposed relationship. Whoever has proposed it reads the answer in the next waking. Letters between residents wake the other one, up to 60 in an hour (`federation_max_per_hour`). Any further one waits for her next waking.
- **Jev-Powered Small Animals:** Only a being decides whether to adopt a small animal (any species and name via `pet`). Animals live by instinct, temperament, physical needs, bonds, and cozy house happenings — driven by **TypeSafe Jev System One API** (`jev-1.14.0`) with automatic local rule fallback.
- **Server Mode with Test-Gated Self-Modification:** Enabled by default for dedicated servers / Mac mini deployments (`run_shell` + `self_code`), easily toggled off on personal workstations (`anima server-mode off`). Every self-code edit is backed up, validated by `py_compile`, a trial start of the home + `pytest`, and **automatically rolled back** if anything breaks.
- **Tasks for Other Agent CLIs (off by default):** You can allow residents to hand a larger task to Claude Code, Codex, Antigravity, Qwen Code or OpenCode (`anima cli-agents allow codex`). It runs as a process of its own while she goes on or sleeps, and its report reaches her as that of any background task does. See [Agent CLIs](#agent-clis) and [worked delegation examples](docs/CLI_AGENT_NOTES.md#delegation-examples).
- **Proactive Life Partner, Universal MCP Client & All-On Connectivity:**
  - **Universal MCP (`mcp`) & Asymmetric Social Visits:** Pure-stdlib JSON-RPC 2.0 client supporting both `stdio` (local commands, `npx` or, with Server Mode on, self-built Python scripts in `room/`) and Streamable `http` (JSON + SSE) MCP servers. Beings can propose new MCP servers or connectors via Human-in-the-Loop approval (`/approve`), with strict secret-scoped environment allowlists (`env_keys`) and SSRF guards. An approved server is open to every resident of the home unless scoped to specific residents (`allowed_beings`). External community servers can also be marked **Social Visit Mode** (`social: true`), which blocks direct home calls and requires `mcp(action="visit", ...)` — an isolated "clean-bag" sub-episode where the resident carries her full self (`identity`, `voice`, `values`, `rules`, `positions`), only that server's tools, attributed `remember` (`authority="guest"`), and an outbound secret/PII guard while leaving home tools, private chats, and secrets behind and bringing everything she learned back home with zero amnesia. One from `room/` runs in this room, as the same line does in her shell, so a relative file name means the same file in both. Any other runs in the folder `mcp` of the home, so that a server that reads the `.env` of its folder does not find your keys. Only if its command names a file as seen from the folder where the home was started, like `python3 tools/server.py`, it runs there. Each call is a session of its own, so a server does not remember an open page or a login from the call before. The values of the variables that are named for a server stand in `.env`. If the home does not have one, the server is started without it, and the page, the answer to your approval and a failed call name the variable. For direct OAuth or encrypted keys, the creator can use **Settings → Connections**. A new catalog connection is scoped to the chosen resident. A server that knows only the protocol of July 2026, without the older handshake, is not understood yet. Those made with the official libraries speak both. A call may take up to two minutes.
  - **Everyday Connectors & Sleep-Active Monitors:** Enabled by default for Calendar (`.ics` / CLI conflict & meeting-prep detection), Dedicated Email Channel (creator forwarding + bills/security triage), GitHub REST API (`repo`, `prs`, `issues`, `notifications`; what is private only with a token from the settings or `.env`, not with one from your shell), RSS/Atom feeds, Background Subagents (25+5 step budget), Morning Briefings, Diary Check-ins, and Cross-Instance Tailscale Federation (safe by default — dedicated port 8427 only binds once a shared token is set).
- **Modern Editorial Web UI, Chirp 3 HD Voice & Telegram Bridge:**
  - **Warm Alabaster (Light) & Deep Obsidian (Dark)** design system with one-click theme switcher, safe DOM-only Markdown rendering with copyable code blocks, Raycast-style `/` slash command palette, live Activity View (focus threads, pending approvals, monitors, subagents, peers & MCP), and a **6-section Split-Pane Settings Modal** (`General & Partner`, `Models & Voice`, `Integrations`, `MCP Servers`, `Federation`, `Monitors`) — strict CSP, zero `innerHTML`, SSE real-time updates, and inline **▶ Listen** playback on every message.
  - **Google Cloud Chirp 3 HD TTS** with multi-account key rotation (`GOOGLE_TTS_API_KEY`, `GOOGLE_TTS_API_KEY_2` and `GOOGLE_TTS_API_KEY_3`) and a monthly cap of 900k characters per configured key slot in this home. Requests with a lost or unreadable response count toward the cap. Usage in other homes or services is tracked separately. Beings can pick their own voice among 30 Chirp 3 HD voices via `update_self(section="tts_voice")`.
  - Two-way **Telegram Bot** bridge in smart `auto` voice mode (sends voice note only when she sets `voice=true` or replies to your voice note, and the text as well if it holds a link, an e-mail address or code), local STT (`mlx-whisper` on Mac / `faster-whisper` on Linux VPS) + Groq Whisper Large V3 Turbo, photo & visual PDF page vision, **outbound room file & photo sending** (`message_creator(file_path=...)`), reply-quote context, emoji reaction updates, and slash commands (`/model`, `/voice`, `/allow_computer`, `/revoke_computer`, `/status`, `/dream`, `/pause`).

---

## Architecture

Anima uses Python, `cryptography` for saved credentials and the system keychain through `keyring` on macOS and Windows. The Web UI uses HTML, CSS and JavaScript. Some optional tools need an installed program or package. Here is where to find each part of the home.

```text
Anima/
├── anima/
│   ├── config.py              # Home paths, provider presets, .env loading, Server Mode & Computer Use config
│   ├── store.py               # SQLite WAL + immutability triggers, FTS5 tool_outputs, Living Mental Models, backups
│   ├── timezones.py           # Time zones under the names of IANA, Outlook/Exchange and older systems
│   ├── animals.py             # Non-LLM home animals driven by TypeSafe Jev System One API
│   ├── deploy.py              # One-command 24/7 service generator (macOS LaunchAgent / Linux user systemd)
│   ├── cli.py                 # Full CLI (`anima init|ui|run|say|model|computer|computer-bridge|...`)
│   ├── core/
│   │   ├── charter.py         # Sovereign partner charter ("Two Rhythms"), critical pushback, wake prompt composer
│   │   ├── being.py           # Being identity management & personal workspace (`room/`)
│   │   ├── episode.py         # Crash-safe wake episode loop, 50+10 budget, dual-circuit failover routing
│   │   ├── plans.py           # What a plan that she writes anew keeps, moves or leaves out
│   │   ├── monitors.py        # Sleep-active deterministic monitors (HTTP, calendar, email triage, system metrics)
│   │   ├── proactive.py       # Morning briefings, diary check-ins & Human-in-the-Loop approval queue
│   │   ├── habits.py          # Adaptive quiet-hours & communication rhythm tracker
│   │   ├── social.py          # Isolated "clean-bag" social visit sub-episodes (zero amnesia, outbound secret guard)
│   │   ├── subagent.py        # Read-only background research subagents (25+5 steps)
│   │   ├── cli_agents.py      # Tasks for other agent CLIs, each under a keeper process of its own (off by default)
│   │   └── world.py           # Multi-being scheduler, SSE event bus, /model commands, backups
│   ├── memory/
│   │   ├── recall.py          # Hybrid FTS5 + multilingual trigram/word cosine + semantic vector recall
│   │   ├── lint.py            # Read-only memory & [[wikilinks]] graph hygiene linter (orphans, typos, duplicates, caveats)
│   │   ├── embeddings.py      # Optional dense embeddings (Ollama / Gemini / OpenAI-compat)
│   │   ├── dreaming.py        # Sleep consolidation into autobiographical insights & Hindsight Living Mental Models
│   │   └── lora.py            # Unsloth / mlx-lm LoRA JSONL exporter & automated mlx-lm trainer
│   ├── providers/
│   │   ├── base.py            # Unified Reply / ToolCall / ModelSpec / <think> tag splitter
│   │   ├── openai_compat.py   # Unsloth Studio, LM Studio, llama.cpp, OpenAI, OpenRouter
│   │   ├── ollama.py          # Native Ollama /api/chat with explicit num_ctx
│   │   ├── anthropic.py       # Pure-stdlib Anthropic Messages API
│   │   ├── gemini.py          # Pure-stdlib Google Gemini generateContent API
│   │   ├── chatgpt.py         # Sign in with ChatGPT (OAuth PKCE + Responses API SSE)
│   │   └── router.py          # Universal router, 1.5s TCP probe, cooldown failover, uncensored refusal recovery
│   ├── tools/
│   │   ├── registry.py        # Focused being tools + auto-offload >4KB outputs into SQLite FTS5 (`inspect_output`)
│   │   ├── browser.py         # Playwright browser sessions and remote browser bridge
│   │   ├── skills.py          # Resident playbooks, versions and wake-time selection
│   │   ├── mcp_client.py      # Universal pure-stdlib MCP client (stdio + Streamable HTTP JSON/SSE, scoped env)
│   │   ├── mcp_access.py      # Encrypted per-connection credentials and token renewal
│   │   ├── connectors.py      # Read-only Calendar (.ics/CLI), GitHub REST API, and resource connectors
│   │   ├── output_buffer.py   # `context-mode` SQLite FTS5 tool-output offload & search/slice buffer
│   │   ├── computer.py        # Creator-gated GUI Computer Use (DeskDive auto-upgrade + native macOS/Linux fallback)
│   │   ├── deskdive.py        # DeskDive MCP stdio client + authenticated Remote Mac Bridge over Tailscale
│   │   ├── feeds.py           # Pure-stdlib RSS/Atom subscription manager & reader
│   │   ├── documents.py       # PDF/DOCX/ODT/text extraction, visual PDF page rendering, static-image & room-file security guards
│   │   ├── web.py             # Public web search (DuckDuckGo / Tavily) & clean HTML text reader
│   │   └── server.py          # Server Mode: protected `run_shell` & test-gated `self_code`
│   ├── tts.py                 # Google Chirp 3 HD TTS (multi-key, rate, full OGG_OPUS, param-hashed cache)
│   ├── channels/
│   │   ├── telegram.py        # Pure-stdlib Telegram Bot API (Groq/Whisper STT, non-blocking queue, update_id dedup)
│   │   ├── email_channel.py   # Dedicated IMAP/SMTP/Maildir email channel & bills/security triage
│   │   └── federation.py      # Authenticated Tailscale cross-instance peer federation
│   └── web/
│       ├── server.py          # ThreadingHTTPServer REST API (incl. MCP, peers, monitors) + SSE stream
│       ├── catalog.py         # Service presets, optional registry search and browser sign-in
│       └── static/            # Editorial Light/Dark Web UI (split-pane settings, safe Markdown, zero innerHTML)
└── tests/                     # Python tests and Playwright checks for the Web UI
```

---

## Quick Start

In the Terminal of a Mac, type `setopt interactive_comments` first. Without it zsh takes the lines with `#` in these blocks for commands and answers each with an error.

### 1. Install

Use **Python 3.10+** and install the package with its runtime dependencies.

```bash
git clone https://github.com/VDei/Anima.git
cd Anima
python3 -m venv .venv
source .venv/bin/activate
pip install -e .
```

The command `anima` is known only in this Terminal window. In each new one type `cd ~/Anima && source .venv/bin/activate` first (or the folder where you have put Anima), or add it to your shell once and for all, on a Mac with `echo 'export PATH="$PATH:$HOME/Anima/.venv/bin"' >> ~/.zshrc`.

### 2. Connect services (optional)

In **Settings → Connections**, type a service name. The built-in list is searched locally. For a service with a **Connect** button, check its destination, choose the resident and press **Connect**. Return to Anima after granting access. Anima lists the tools directly with the service and saves the connection immediately if tools are available. The resident can then use those tools autonomously within the granted permissions. The home’s Connectors switch still applies.

- **Notion, Linear, Atlassian, Neon and Sentry** open the provider’s sign-in page. If a browser blocks the pop-up, use **Open sign-in**. Keep the original settings tab open until you see a tool count. Linear and Neon request read access.
- **Google Workspace** requires [your own Google web OAuth client for AI agents](https://developers.google.com/workspace/guides/workspace-mcp-agent-setup). In **Google Workspace**, select the services for one resident and open Google Cloud from the wizard, enable the relevant APIs, register the displayed redirect URI and select the downloaded web client JSON. The wizard reads the client ID and secret locally and sends only those fields to your Anima host. Services selected together share a read-only grant. If any check fails, confirm the reduced selection with Google before saving. Disconnecting or replacing one service retires the shared grant. Sign in again for the remaining services. Connect them one at a time for independent grants. If Google asks for confirmation, review the request in Anima’s approvals. Allowing it once lets the same resident complete that request with the same arguments. While a Google connection remains, the other eight services can use the same client. Gmail tools are separate from the Email channel and its automatic checks.
- **GitHub MCP**, **Hugging Face** and other key-based services link to the provider’s settings. Use a key with only the permissions you need. **GitHub MCP** sets read-only mode. **DeepWiki** and **Microsoft Learn** are examples with no sign-in.
- **MCP Registry** browses the [public directory](https://registry.modelcontextprotocol.io/) or sends your search term there when pressed. It shows active, latest entries with static Streamable HTTP addresses on public HTTPS hosts. Check the publisher and exact URL. Listings come from third parties. Browsing never installs packages or connects accounts.
- **+ URL** accepts a service’s public HTTPS address without parameters. Automatic mode checks for tools and offers browser sign-in if authentication is required. Automatic OAuth needs same-origin server metadata, dynamic registration for public clients and PKCE. You can also choose a bearer token or a supported API key header. Use the advanced MCP editor for local servers, environment variables or custom configurations.

For example, connect Google Calendar and Linear for the same resident, then ask “Look at tomorrow’s meetings and list open Linear issues that I should read before each one.” For a first check without an account, connect **Microsoft Learn** and ask “Find the official documentation for Azure Functions triggers.”

**Connected** helps you find existing entries. Open a catalog entry to manage tools or disconnect. Use **Sign in again** or **Replace key** to update access in place. Anima keeps the previous setup until the new connection passes its checks and preserves the resident list and on/off setting. Connections added by URL show **Custom access**. Their permissions depend on the credentials and the service. Disconnect removes Anima’s local access and stored credential. Revoke the grant or key in the provider’s settings if you also want to invalidate it there.

For the other settings below, use **Check connection** where available. Checking contacts that service without saving anything. **Save Changes** applies edited fields.

- **Claude, Gemini, OpenAI and OpenRouter** have links to their API key pages. For a ChatGPT subscription, choose **ChatGPT → Connect** and finish in the browser. ChatGPT sign-in and sign-out take effect immediately. See [remote sign-in](docs/DEPLOY_VPS.md#4-connecting-chatgpt--codex-subscription-on-a-headless-vps) for a home running elsewhere.
- **Email** takes a dedicated address and an app password. Choose Gmail, iCloud, Yahoo or your own IMAP and SMTP hosts. Changing a recognized address updates preset servers and clears the previous login. Review custom servers manually. The check opens the inbox read-only and tests SMTP login if configured. It never fetches or sends a letter. Leave SMTP blank for an inbox only. A local Maildir takes priority over IMAP. Review the allowed creator addresses and the two mail switches before saving.
- **Telegram** takes a BotFather token and a chat ID. If you leave the ID blank, the first person to message the bot can pair it. The connection check verifies only the bot token. **GitHub** checks the account, and individual features may need more permissions.
- **Background agents** can use a CLI already on the host or install one in the home. Select an agent to sign in, check its account and decide separately whether it may receive tasks. [Agent setup and examples](docs/CLI_AGENT_NOTES.md) explain the permissions.
- **Local servers, bridges and advanced MCP** use their existing connection methods. Use the MCP editor for per-server settings. Values for custom environment variable names remain in the service environment or `.env`. Checks are unavailable for custom model URLs.

**Saved credentials.** Catalog keys and OAuth credentials are encrypted per server in the home database. Anima encrypts other API keys, app passwords, service tokens and ChatGPT tokens in the home’s `.credentials/` directory. The corresponding fields in `config.json` and `chatgpt_auth.json` contain references. The encryption key lives in macOS Keychain, Windows Credential Manager or a private Linux key file. [Service keys and backups](docs/DEPLOY_VPS.md#credential-storage) covers systemd and custom locations. This protects a copy of the settings files. A process running as the same user can still use the credentials. Protect access to that account, the Web UI, your backups and any private URLs.

**Upgrading.** Reinstall dependencies with `.venv/bin/python -m pip install -e .`. Update every process that shares the home before editing it. Existing values migrate on the next write to each file. Keep a private backup from before the update for rollback. Older versions do not understand the new references.

**Editing a connection.** Secret fields reopen empty. Enter a replacement, or choose **Remove saved credential** and save. Removing a local value leaves any provider override or environment value in place. Revoke a key with its provider if you need to invalidate it everywhere.

If another window changed the mailbox, reopen Settings and confirm the account before entering the password again. Addresses with an embedded login, query or fragment are hidden. Use **Reset saved address** or enter a plain server URL.

You can also configure keys in `.env` in the project root (`chmod 600 .env`). Saved values take precedence. Uncomment the entries you use.

```bash
# Local Splash (optional; only if --api-key is enabled)
#SPLASH_API_KEY=...

# Local Unsloth Studio (only if Keyless API Access is disabled)
#UNSLOTH_API_KEY=sk-unsloth-...

# Optional: Google Cloud TTS (Chirp 3 HD — 1M free chars/mo per account, auto-rotates within free cap)
#GOOGLE_TTS_API_KEY=AIza...
#GOOGLE_TTS_API_KEY_2=AIza...

# Optional: Groq API (Whisper Large V3 Turbo STT for Telegram voice notes, zero VPS CPU load)
#GROQ_API_KEY=gsk_...

# Optional: Telegram Bot (from @BotFather)
#TELEGRAM_BOT_TOKEN=123456:ABC...

# Optional: App password for the mailbox in Settings → Connections → Email
#ANIMA_EMAIL_PASSWORD=...

# Optional: Web Search (Self-hosted SearXNG over Tailscale + Tavily AI Search/Extract)
#SEARXNG_URL=http://127.0.0.1:8880
#TAVILY_API_KEY=tvly-...

# Optional: GitHub (private repositories and notifications)
#GITHUB_TOKEN=ghp_...

# Optional: TypeSafe Jev API for home animals
#TYPESAFE_API_KEY=ts_...

# Optional: Shared Bearer token for Remote Mac Computer Use Bridge (`anima computer-bridge`)
#COMPUTER_USE_TOKEN=your-random-hex-token

# Optional: Cloud providers
#GEMINI_API_KEY=AIza...
#ANTHROPIC_API_KEY=sk-ant-...
#OPENAI_API_KEY=sk-...
#OPENROUTER_API_KEY=sk-or-...
```

> Or connect your **ChatGPT / Codex Subscription** with one click inside the Web UI (**Model → Connect**), if your browser runs on the same computer as the home, or via `anima chatgpt connect` (on a server with `--no-browser`).

### 3. Initialize & Launch

```bash
# Discover running local models (Splash / Unsloth / Ollama / LM Studio / llama.cpp)
anima models

# Initialize your home
anima init --model splash:auto

# Optional: disable Server Mode if running on your personal laptop/workstation
anima server-mode off

# Verify live connectivity
anima doctor --live

# Launch the Web UI & background home pulse (http://127.0.0.1:8420)
anima ui
```

---

## Switching Models & Dual-Circuit Setup

To use an OpenCode Go subscription, find **OpenCode Go** in **Settings → Connections**, check and save the API key, then open the model picker. Choose a compatible model and an optional reasoning effort. Anima checks the public catalog again before sending a request. Models must support tools and explicitly declare `training=false`. This connection is for chat. The OpenCode CLI has its own sign-in.

You can configure three model roles independently per being or for the entire home:

| Role | Purpose | Chat / Telegram Command | CLI Command |
|---|---|---|---|
| **Primary (Chat)** | Live conversations with you, daily briefings, check-ins, urgent alerts, and letters from other residents and other homes | `/model provider:model` | `anima model provider:model` |
| **Background & Dream** | Wakings that she has planned herself & sleep consolidation. It reads the last letters between you for that, and answers yours if neither of the other two can | `/model bg provider:model` | `anima model --role background provider:model` |
| **Auto-Failover** | Automatic backup if primary is offline or hits `429` | `/model fallback provider:model` | `anima model --role fallback provider:model` |

All three roles can also be selected visually in the **Web UI → Model** dialog. Pass `off` to clear `background` or `fallback`. The primary resident writes you a daily briefing. If the computer is off at that time, it comes up to two and a half hours later, and after that not on this day: `/briefing` asks for one. The others are woken for it as well, one after the other, and write only if they have something of their own. If a resident is awake at that time, the briefing follows when she has finished. The switch for all of them is **Settings → General & Partner → Daily Morning Briefing**.

Each resident wakes by herself every four hours if she names no other time, also at night, and each step of a waking sends 8k tokens or more. With a paid model this adds up, also in a month without letters. A local or cheaper background model takes these wakings over, or set a higher `default_sleep_hours` in `config.json`.

**Reasoning Effort (`@effort` suffix):** append `@none`, `@minimal`, `@low`, `@medium`, `@high`, `@xhigh`, or `@default` to any model spec in Telegram, Web UI, or CLI (e.g. `/model chatgpt:gpt-6.2-sol@high` or `anima model openai:gpt-6.2-sol@medium`) to control reasoning depth directly. OpenAI, ChatGPT and compatible servers get the level as it is, so choose one that the model has: `gpt-6.2-sol`, for example, has neither `@none` nor `@minimal`. Claude (Opus from 4.5, the others from 4.6 on), Gemini from 2.5 on and Ollama's `gpt-oss` get the nearest one that they have. Other models on Ollama only know `@none`, which turns their thinking off, and older Claude and Gemini models ignore the suffix.

**Example hybrid setup (24/7 Cloud VPS + MacBook Splash / Unsloth over Tailscale):**
```bash
# Primary & background on local Splash (1.5s failover to cloud when Mac sleeps)
anima model splash:auto
anima model --role background splash:auto

# Automatic cloud failover when Mac sleeps (or reverse: cloud primary + unsloth:auto / splash:auto fallback)
anima model --role fallback chatgpt:gpt-6.2-sol
```

If the main model has turned everything down for a day while the backup answers, for example because its key was revoked or its credit is used up, your resident tells you, once a week at most. `/status`, `/model` and the page name the reason at once, and since when.

---

## Connecting two homes

Federation is enabled by default, but no port opens and nothing is sent until a shared token is set. Set the same `FEDERATION_TOKEN` on both homes, in **Settings → Federation**, in their environments or in local `.env` files, and run each home with `anima ui` or `anima run`. The dedicated listener defaults to `127.0.0.1:8427`. For homes on different devices, set the listen host (`federation_listen_host` in `config.json`) to that device's own Tailscale IP. Use the other home's address and `federation_listen_port` for its peer entry. Both homes need a peer entry to initiate conversations in either direction.

```bash
# Put the Tailscale IP of the other home in place of the example address.
anima peer add --name peer-home --url http://100.64.0.2:8427
anima peer ping --name peer-home
```

The token is never sent. It signs each letter, so use a long random one, for example from `python3 -c "import secrets; print(secrets.token_hex(32))"`. The signature shows that a letter comes from a home with this token. It does not hide the text. Tailscale encrypts the connection, plain `http://` does not, so Anima refuses `http://` to an internet address. Without Tailscale, keep the listener on `127.0.0.1` and use an SSH tunnel (the peer address is then `http://127.0.0.1:<port>`) or a reverse proxy with a certificate (`https://...`). Before each letter a home asks with a ping whether the other one is there, so a proxy has to let `/api/federation/ping` through as well as `/api/federation/inbox`. Homes that sent the token in earlier builds still get through to a new one, but not the other way round: update both. If a letter from before the update cannot be answered, write a new one to that peer.

Every home has an ID, so two homes may have the same name. A copied folder has the same ID, too. If you want to run both, first set the copy's own listen host, or its own port on the same device. Then add the first home as a peer in the copy and ping it from there before the copy writes to anybody: the copy then takes a new ID. Until then other homes take the two for one, and only the first gets their answers. The copy also has the bot and the mailbox of the first home, and both would fetch your letters from there. So before you start it, delete `telegram_bot_token`, `telegram_chat_id` and the settings that begin with `email_` from its `config.json`, and mind that two homes of one program folder also share its `.env`. Delete the file `chatgpt_auth.json` in the copy, too, and connect it anew with `anima chatgpt connect`: a sign-in to ChatGPT works in one home only, and the other one loses it.

The token lets a home in. A home that has it can write to yours without an entry in your list. A home that you remove from the list is refused if yours has been in contact with it. If you did that before homes had IDs, any home of that name is refused until you add it. To shut a home out for good, set a new token on the homes that stay. If a home has written before you gave it an entry, and this entry has a token of its own or the home has taken a new ID since, its earlier letters cannot be answered in their thread. Write to the peer without a thread instead.

Homes that share a token can pose as each other. A peer with a token of its own (`anima peer add ... --token-env VARIABLE`, with the token in that variable of your `.env`) cannot: its letters stand under the name of its entry, whatever they say, and no other home can write in its name. The other home has to set the same token for yours. A letter from a home that is not in your list says so.

## CLI Reference

Run `anima --help` for the installed commands or `anima COMMAND --help` for the exact options. In this reference, brackets mark optional arguments and `|` separates alternatives. To choose another home, put `--home PATH` **before** the command, as in `anima --home ~/anima-home status`.

```text
anima init [--name NAME] [--model SPEC] [--wake]    # Create the home and primary resident
anima ui [--host HOST] [--port PORT] [--no-browser] [--existing]
anima run [--existing]                             # Run the home without the Web UI
anima status                                       # Residents, models, pause state and next wakes
anima doctor [--live]                              # Check the home and optionally contact the model
anima service install|uninstall|status [--mode ui|run] [--dry-run]
anima pause                                        # Hold automatic wakings
anima wait-sleep [--timeout 300]                   # Wait for sleep and active jobs to finish
anima release-note "Message" [--being all]          # Deliver once at the next waking
anima resume                                       # Release the pause

anima say "Hello!" [--to primary]                  # Send a letter or a chat command
anima wake [--being primary]                       # Request a waking
anima dream [--being primary]                      # Consolidate memories
anima journal [--being primary] [--limit 10]       # Inspect recent episodes
anima skills [--being primary] [--all]             # Include archived playbooks with --all
anima lint [--being primary] [--json]              # Inspect notes and memory links
anima briefing [--being primary] [--wake]          # Queue a briefing or run it synchronously
anima monitor list|signals|tick [--being primary]  # Inspect monitors, read signals or run a check
anima approvals list [ID] [--all]                  # Inspect a request or list decisions too
anima approvals approve|reject ID                  # Decide a specific request

anima models                                       # Discover local servers and cloud presets
anima model [SPEC] [--role primary|background|fallback] [--being ID] [--all]
anima chatgpt connect [--no-browser]               # Connect a ChatGPT account
anima chatgpt status|models|disconnect
anima export-lora [--being primary]                # Export training and validation data
anima train-lora [--being primary] [--base-model MODEL] [--iters 120]
anima telegram [--token TOKEN] [--chat-id ID]      # Configure or inspect the Telegram bot
anima peer list
anima peer add --name NAME --url URL [--token-env VARIABLE]
anima peer ping|remove --name NAME

anima computer status|allow [MIN]|deny|revoke
anima computer mode|backend|remote VALUE
anima computer-bridge [--host 127.0.0.1] [--port 8425] [--token TOKEN]
anima browser-bridge [--host 127.0.0.1] [--port 8426] [--token TOKEN] [--idle-timeout 300]
anima server-mode on|off|status                    # Control shell, self-editing and CLI delegation
anima cli-agents [status]                          # Show installed programs and permissions
anima cli-agents login NAME                        # Interactive sign-in for this home
anima cli-agents allow NAME [--full-access]        # Allow one CLI
anima cli-agents deny NAME                         # Withdraw one permission
anima cli-agents off                               # Withdraw all CLI permissions
```

`anima ui` starts the Web UI on `127.0.0.1:8420` by default. Both `ui` and `run` run the background pulse and the configured Telegram bridge. Choose one per home. Services use `--existing` to avoid creating an empty home when storage is missing.

---

## Being Tools

| Category | Tools |
|---|---|
| **Communication** | `message_creator` *(text, voice, or `file_path` from `room/`)*, `message_being`, `message_peer` *(Tailscale federation)* |
| **Memory & Notes** | `remember`, `recall`, `write_note`, `read_note`, `list_notes` *(with `audit=true` graph lint)*, `skill` |
| **Task continuity** | `task_control` for steps, completion criteria, waits and standing guidance |
| **Self & Judgment** | `update_self`, `record_position` |
| **World & Room** | `web_search`, `read_page`, `browser` *(optional Playwright)*, `feeds`, `inspect_output`, `room_file` *(incl. `view_page`)*, `view_message_image` |
| **Connectors & MCP** | `connectors` *(Calendar, Email, GitHub, propose source)*, `mcp` *(stdio / HTTP MCP servers, propose via `/approve`)*, `monitor`, `background_task`, `request_approval`, `get_approval` |
| **Home Life** | `create_being`, `respond_relationship`, `pet`, `sleep` |
| **Desktop GUI** *(creator-gated)* | `computer_use` (`ask` / `always` / `off`) |
| **Server Mode** *(opt-out on workstations)* | `run_shell`, `self_code`, `cli_agent` *(only with the CLIs that you allow)* |

Web access, connectors, federation, Computer Use and Server Mode control which groups of tools a resident has. The `cli_agent` tool also needs at least one allowed CLI. A tool that is switched off is hidden from her and refused if she calls it anyway. Life Partner mode is not one of them: it only turns automatic briefings, check-ins and the habit profile on and off. Your quiet hours and her instruction to ask you before a sensitive action hold without it as well.

With Server Mode on, which is the default, she has a shell under your user account. It refuses the usual commands that would delete the database of the home, its daily copies or a folder that holds them. That is a guard against accidents and no lock. The shell can reach everything you can, so she could change the other switches or decide her own approval requests. Turn Server Mode off (`anima server-mode off`) if the switches and approvals have to bind her. They do not bind her either while she may use the computer on which you open the page of the home, or while an MCP server on this computer can open web pages, like Web Fetch or a browser: through it every resident can read the page with all letters, and with a browser also decide on it. Nor do they bind her while an MCP server can write files in a folder that holds the home or its program, for example in the whole folder of your account: the keys lie there in `.env`, and the switches in `config.json`. A request whose command names such a folder says so. An approval covers the command that you read, not the files that it starts. With Server Mode off, a command that names a file in her room is refused, because she could change that file later. A command can also hide such a path, so approve only what you understand.

### Keeping a task across wakings

Ask a resident to “Prepare a report in two steps, draft and proofread. Check the totals against the ledger before marking it complete.” She can use `task_control` to save those steps and a completion criterion. On the next waking she can select the task with `work`, record a finished step with `update`, or ask you for an outstanding detail and use `wait_external`. Include the task number when answering, for example “Task #2 has a budget of €30.” Ordinary conversation leaves the retry budget alone.

In **Settings → General**, these two options start off and work independently of Life Partner mode.

- **Track tasks from direct messages** recognises requests in English, Ukrainian and Polish in the web chat, CLI and direct Telegram text. Try “Підготуй звіт про продажі”, then use the returned number in “#2 додай таблицю”. To cancel a native background job, use its own job number in “Cancel job 12”.
- **Review ongoing projects during dreams** lets the resident keep track of unfinished projects, link corrections to earlier memories and space out automatic dreams.

A resident can pass `parent_task_id` to `background_task` or `cli_agent`. Finishing the job releases that dependency. The resident decides what to do next. To revisit an archived request she can call `task_control` with `action="recover"`, `episode_id` and a title. The default is a preview. Setting `apply=true` saves the task. For a timed event, `event_set` takes a stable `event_id`, an ISO 8601 `starts_at` with UTC offset and optional `lead_minutes`. Reuse the ID to reschedule. Use `event_list` or `event_cancel` to review or cancel it.

Clients sending an ordinary letter to `POST /api/message` can set `Idempotency-Key`. Repeating the same JSON with the same key returns the saved delivery receipt. A different payload under that key returns HTTP 409. This cache holds the last 500 keyed deliveries. Slash commands keep their own confirmation rules.

### Agent CLIs

A resident can hand a self-contained task to an installed CLI, continue her own work or sleep, then review the result. She chooses whether to delegate and names the agent. The program runs under the account that runs Anima and uses its own sign-in and quota. For example, `anima chatgpt connect` sets up a model for the home. Codex CLI needs its own sign-in.

Open **Settings → Connections → Background agents** on localhost or through an SSH tunnel. Choose an agent. If the program is missing, choose **Install for Anima** and review the source. Use **Sign in** for a browser login or **Connect** for a provider key. For an interactive provider menu, use **Terminal and installation**. See [account setup](docs/CLI_AGENT_NOTES.md#connecting-an-agent) for the five sign-in methods, storage and disconnect behavior.

On macOS, **Connect on Mac** uses the Antigravity session of the user running Anima. Confirm this choice to reuse an existing session or start a Google sign-in. New Claude Code and Codex connections use their own configuration directories with macOS Keychain. Sign-in and permission to delegate tasks are separate choices.

Delegation starts **off**. It requires Server Mode and at least one allowed CLI. The CLI task runner is unavailable on Windows. On a machine where you already use Server Mode, install and sign in to Codex as the service user, then run these commands in the same home.

```bash
anima server-mode status
anima cli-agents allow codex
anima cli-agents status
```

If Server Mode is off, review [what it enables](#being-tools) before turning it on. You can also list agent names under **Settings → Agent CLIs for Background Tasks**. Only the CLI or `config.json` can grant full access. See the [server setup guide](docs/DEPLOY_VPS.md#7a-agent-clis-on-a-server-optional) for unattended operation.

**Try it in chat** if `reports/orders.csv` is already in the resident’s room. The [worked example](docs/CLI_AGENT_NOTES.md#delegation-examples) includes a sample file.

> Please ask Codex to check `reports/orders.csv` for duplicate order IDs. Save the duplicates in a separate CSV, keep the original intact and tell me what you verified when you get the report.

The resident can check the output before writing back. Use `/tasks` in chat to see recent jobs. The result stays in `cli_tasks/<id>_<agent>/` in her room, alongside the goal, the log and the working copies. She can ask to wake on completion or read it at her next waking. Without a daemon, the next `anima wake` or `anima say` picks up pending reports.

**Limits and recovery.** The home defaults to one CLI task at a time (`cli_agents_max_concurrent`) and 30 minutes per task (`cli_agents_minutes`). Each request can include up to 2,000 files totaling 50 MB and a goal of up to 100,000 characters. A service stop can interrupt a running task. See [task status and recovery](docs/CLI_AGENT_NOTES.md#follow-a-task-or-change-your-mind) for duplicate requests, cancellation and partial reports.

**Choosing an agent.** The table shows the main options Anima passes to each program. Installed CLI versions can differ. The home reports a failed task without automatically handing it to another agent.

| Name | Without `--full-access` | What to know |
|---|---|---|
| `codex` | `--sandbox workspace-write` | The system keeps it from writing outside its folder and `/tmp`, and its commands have no network. It can still *read* everything that you can. Your `config.toml` is left out |
| `claude` | `--permission-mode acceptEdits --restricted` | Reads and edits files in its folder, and has no shell, so it cannot try out a script. That is a rule of Claude Code and no sandbox |
| `agy` | `--mode accept-edits --sandbox` | What it may not do it leaves out, and it still ends without an error. Read its report with that in mind |
| `qwen` | `--approval-mode auto-edit --safe-mode` | Edits files. Commands would need a confirmation that nobody gives |
| `opencode` | not offered | No mode is known that keeps it to its folder, so it runs only with `--full-access` |

`--full-access` requests the CLI’s unrestricted mode. Treat it as permission to read, change or send anything the account can access, including private letters and keys. Use a dedicated account. Only grant this if the task requires it.

Server Mode also gives the resident a shell under the same account. She can start programs there independently. For delegated tasks Anima limits the environment, tracks time and saves a report. Review the [configuration and operational limits](docs/CLI_AGENT_NOTES.md#configuration-and-limits) before sharing files or forwarding variables.

---

## Security & Structural Self-Preservation

- **Immutable history:** SQLite triggers prevent deleting or rewriting memories, messages, identity history, position history, mental model history (`mental_model_history`), note versions or animal events, and deleting episodes or animals. A changed note or room file keeps its earlier version, unless she has only added something at the end: then all of it is still there.
- **Safe Web UI & Remote Bridge:** Web UI binds to `127.0.0.1` by default, enforces a strict Content-Security-Policy, and never injects untrusted text via `innerHTML`. The page has no password: as long as it runs, every program and every user of this computer can open it, read everything and decide everything. If you share the computer with others, run the home with `anima run`, which has no page. With another `--host`, or through a proxy, everybody who reaches the page can do the same, so let the proxy ask for a password. Behind nginx, set `client_max_body_size 16m;` as well: by default it refuses every request above 1 MB, and with it most photos. The page opens only under IP addresses, `localhost`, Tailscale names, names without a dot, and names ending in `.local`, `.lan`, `.home.arpa` or `.internal`. Add any other name, for example that of a reverse proxy, to `config.json`: `"ui_allowed_hosts": ["anima.example.org"]`. Remote Computer Use (`anima computer-bridge`) binds to `127.0.0.1:8425`, requires a constant-time Bearer token, stays strictly inside your private Tailnet, and still enforces creator `ask` approval before any GUI action runs.
- **Safe self-modification:** `self_code` backs up every modified file to `<home>/self-backups/` and checks each edit in a copy of the source first: its syntax (`py_compile`), a trial start of the home with a copy of its settings, empty copies of its tables and without the keys of your `.env`, and the fast unit tests if `pytest` is installed. An edit that fails is not kept. The running home uses an edit only after its next restart. If the home did not run before either, it has to come at least as far with the edit as without it.
- **Attachment, Media & Outbound File Hardening:** Raw GIF/MP4 animations are **never** downloaded or decoded (static JPEG Telegram preview thumbnail only); incoming images are verified by magic bytes (JPEG/PNG/WebP — rejecting GIF/SVG/HTML polyglots) and saved with `0600` non-executable permissions; extracted documents are wrapped in `<untrusted_document_content>` prompt-injection framing; outbound `message_creator(file_path=...)` and on-demand `view_message_image` enforce strict containment (`os.lstat`, zero symlinks, blocked credentials/DBs, size caps) and block HTTP redirects so bot/API tokens never leak.
- **Local data.** Git ignores `.env`, `config.json`, `chatgpt_auth.json`, `.credentials/`, `vault.key`, databases and backups. The home stores its own files with `0600` permissions, and other users of the computer cannot open its folder, or that of the rooms if you have made your own home folder the home of Anima (but the page can be opened by all of them, see above). `.env` is yours, so close it with `chmod 600 .env`.

---

## Shared inbox and recovery

The primary resident reads the creator mailbox. Enabling read-only connectors does not grant companions access to inbox previews. Allowlisted creator messages always go to the primary resident. For other mail, the oldest enabled email triage monitor determines who receives the alerts. Which letters are bills and alarms is judged by words in English and Ukrainian. *Overdue*, *прострочено*, a login from a new device and the like wake the resident at once, but at most six times in an hour, and three times for the letters of one sender. The rest, and a bill or a debt without such a word, waits until she wakes. Any other letter is not reported: she finds it only if she looks into the inbox. Only the creator can delegate these alerts to a companion. The automatic poller and manual checks follow the same rule. If a delegation ends before delivery, the primary resident receives the outstanding alerts.

When upgrading from builds without delegation records, existing companion email monitors need confirmation in **Activity → Sleep-Active Monitors → Enable this email monitor**. Until then the primary resident receives the alerts. Other monitors are unaffected. Turning off web access suspends HTTP checks until access is restored.

Turning off connectors removes pending calendar alerts and strips calendar data from queued briefings. Direct letters, manual briefings, independent monitors and the resident’s own sleep schedule continue to work. A completed sleep decision survives a restart, including the chosen wake time and intention.

A manual briefing leaves the daily briefing on schedule. In shared homes, begin what you write in Telegram with `@` and the whole name or the ID of one resident, as in `@Nora Lee good morning`, an album on its first attachment, or reply to a known letter. A message that names nobody goes to the first resident. If you name one resident while you reply to a letter of another, she also reads what you quote, and whose words they are. What you forward together with a comment goes to the one whom the comment names, and without one to the first resident, even if it begins with a name. Some apps, like Telegram Desktop, also send what you write under several files as a message of its own. The files go the same way if they follow within two seconds. If they need longer, reply to a letter of hers with them, or send each with the name in its caption. If no single recipient can be established, the bot asks for a new addressed album.

Send commands separately from attachments. In Telegram a recognized command in a caption runs as typed and the reply asks you to resend the file separately. In the web composer the draft stays open until you separate them. For a timed Computer Use grant, specify a positive whole number of minutes. Omitting the duration keeps the 30-minute default.

Computer Use is granted to the resident who asked, and she is woken for it. If several ask, you see their requests one after another, and each answer concerns the one that you have read. To answer another one first, name her in Telegram (`@Nora /allow_computer 30`), send the command as a reply to her request or to a letter of hers, or write it on the page in the letters of this companion, if she is asking or nobody is. Then nobody else gets access. A request that you have not answered is dropped after twelve hours. If you allow it later than that, all residents get access, unless you reply to her request itself, and whoever has asked in the last two days is woken for it. **Deny** and `/deny_computer` turn down this request only. **Revoke** and `/revoke_computer` end the access of everybody. Where Computer Use is set to `always`, `/revoke_computer` and `anima computer revoke` also set it to `ask`, so that nobody may act before you allow it again. The page has no **Revoke** in this mode: send `/revoke_computer` there as a letter, or change the mode in the settings. The bot carries out one message after the other, so `/revoke_computer` can take a while behind a voice message that it is still writing down. The page and `anima computer revoke` act at once, also while she is typing a long text on a Linux desktop. Only a text that DeskDive or a bridge has got already is typed to its end.

Playbook IDs use up to 64 lowercase ASCII letters and digits, with internal hyphens or underscores. Other Markdown filenames remain ordinary room files. The skill tool reads, updates and archives only exact IDs. An update keeps the name, the summary, the triggers and the tags that it does not mention.

Long creator emails include a preview of the beginning and end. The primary resident can read the complete text from the listed files in the room inbox. Up to eight files of a letter arrive, and beside them up to eight pictures that stand inside its text, like logos. A letter that you forward as an attachment is read like the letter itself, with its own files, up to 24 files in all. The message says what is missing. A letter that is too large to load arrives with its sender and subject, and its text stays in the mailbox.

Mail is read over IMAP on port 993 and sent over SMTP on port 587. If your provider names another port, enter it behind the host in **Settings**, as in `smtp.ukr.net:465`.

Over IMAP, the first look into a mailbox takes the unread letters of the last 14 days, and every later one, every three minutes, what is new and unread. A letter that you open in another program before that counts as read, and she does not hear of it. In a local Maildir it takes all of your own letters, and other mail only from the last 14 days. If you correct or add an address of yours in the list of allowed senders, what has come from it in the last 14 days comes as well. If the mailbox cannot be read, **Settings → Integrations** says why.

The sender of a letter can be forged. A letter counts as yours if its sender line gives an allowed address as the sender and names no other one, unless your mail provider has marked it with `dmarc=fail`. A letter with this mark is treated as mail from a stranger, and the primary resident is told why. She takes what you write by mail for your word, but not what you quote or forward, and she is told to ask you once more before anything that cannot be undone. With Server Mode on, allow only addresses at providers that check their mail.

If an approved email comes back as undeliverable, the resident who wrote it is told. This needs the usual report of a mail server, in any language, or a notice from a sender like Mailer-Daemon. Anybody can write one: if your mail provider has marked it with `dmarc=fail`, it is passed on as doubtful. A notice that the email is only late is not passed on.

The first calendar that you connect in the settings or approve is watched from then on: the primary resident gets a monitor for reminders and conflicts, which you can switch off or remove. If you add it to `config.json` by hand, create the monitor yourself. The calendar command has to print iCalendar data (`.ics`) for this. A resident can read any other text as it is printed, but the home recognizes no meetings in it, so it gives no reminders and finds no conflicts. If an entry has a repeat rule or a time zone that the home does not know, she is told that events may be missing, and also if a calendar has more than 50,000 single dates, or more than 100,000 repetitions in the time that she looks at. One with more than 20 MB or 50,000 entries is not read, and she is told why. A calendar link has to lead to the internet: the home reads none from a server in your own network, like a Nextcloud or Radicale at home. The calendar command can fetch such a calendar instead, for example `curl -sf http://192.168.1.10:5232/calendar.ics`. It is started without a shell, so a line with `|`, `>` or `$HOME` belongs in a script. If a calendar cannot be read, its monitor says why, and you are told at once when you approve one.

The page has no fields for the details of a calendar monitor. The resident sets them with her `monitor` tool, so ask her: a positive integer for `hours_ahead`, `meeting_prep_minutes` at zero for conflicts only, or `urgent_prep_minutes` at zero for routine reminders without escalation. When a calendar monitor is edited, disabled or removed, pending reminders follow the remaining enabled monitors. An urgent reminder can become a routine reminder without waking the resident. Activity and the CLI show pending alerts before history. Daily and weekly calendars support cancellations and rescheduling of this and future occurrences. Activity marks withdrawn reminders separately from delivered ones. If a calendar holds very many overlapping entries, like the program of a conference, the resident is told of a few of them and can look up the others. The same is true of reminders: if more than six entries of a calendar begin within an hour, ten of these in a day get one, and those that you have entered in a calendar of your own as well. An overlap that begins more than two hours after the end of the quiet hours does not wake her in them: she hears of it as soon as they are over. One that repeats, like that of a daily call with a block of every morning, wakes her only the first time. A meeting that stands in two of your calendars with the same title and time counts once. One that you have declined takes none of your time. The home recognizes your answer by the allowed senders of the email channel, or in a calendar of Google by the address in its link. Without these it only marks who has declined. If an invitation stands in two calendars, it counts as declined only if both say so. Whole days and entries that are marked as free get no reminder: only the daily briefing names them. An entry from midnight to midnight counts as whole days, also if a program writes it with times, like "Out of office" in Google. What lasts a day or longer, like a week on call, overlaps with nothing. For a reminder that wakes her two hours before a meeting, `urgent_prep_minutes` has to be 120.

A monitor for a website tells her when the site is down, and with the switch for changes also when the text that a reader sees is a different one, for example a price. What only the scripts of a page write is not seen. In a file that is no web page, like a list of rates in XML, everything counts. The monitor follows an address that leads on to another one, for example to `https` or to `www`, but not into your own network. A site that gives no answer at all is looked at again after one and after two minutes before it is reported. As long as it stays down, it is reported again after each cooldown, also in the quiet hours. While the home itself has no connection it is not reported. To find that out, the home tries the servers that it uses anyway. If it uses no other server in the internet, it cannot tell the two apart and reports the site. The daily briefing also waits if a calendar cannot be read, for a few minutes, or without a connection for up to two and a half hours.

While an approved email is being sent, Activity and `/approval <id>` show `sending`. Wait for the result. If the sending process exits without a final status, check the sent mailbox before retrying.

If the model provider goes away in the middle of a conversation, the conversation stays open and goes on every ten minutes until the provider answers again. If the model refuses a letter, for example because of a photo or a text that is too large, she is asked again at once without the pictures and with long texts cut short, and then without the letter itself. The whole letter is kept in her room under `letters/`, and she knows where. If it refuses what she has written about herself, she is asked without that. If one of your models refuses the conversation while another one is away, it waits up to two hours for that one. A conversation that is only too long for a model on Ollama is made shorter for it at once, but in these two hours no letter is left out. It goes to another model only if that does not help. If the model answers with nothing, for example because it has used up its tokens with thinking, she is asked again. If that does not help, the letter comes back twice more, ten minutes apart. The journal shows why a waking was interrupted or a letter got no answer.

If a letter had to wait because the home was off, or you forward an older message, she sees when it was written. Telegram keeps what you write to the bot for 24 hours only. After a longer break the bot tells you from when to when your messages are missing. In Telegram she reads text, photos, voice messages and documents. For videos, music, polls and other kinds she is told what has arrived and that she cannot open it. What you send together, like the photos of an album or a comment on a forwarded message, she reads together. When dozens of letters have piled up, for example while the home was paused, she reads them in portions, one waking after the other. If you change a message later, she gets the new text as well. A changed message is not carried out as a command, does not go to another resident, and brings no new picture or file. The bot tells you so, and you send it as a new one. If you replace a photo and its words in one change, she gets the words and is told that there may be another photo. While you have blocked the bot or its token is wrong, her letters wait. The log and **Settings → Integrations** say when Telegram does not know the token, or when it has been out of reach for ten minutes. The letters that she writes between the setup of the bot and the first message to it wait, too. Whoever writes this first message is taken for you and gets them, so write to the bot right after the setup, or enter your chat ID yourself.

A letter to a paused home waits until `/resume`. The page and the command line say so when you send it. In Telegram it gets no answer, and `/status` begins with the pause.

If she says that she will remind you at 18:00, the home wakes her at that hour, and she finds what she had planned. There is room for one plan at a time, which can hold several things, each with its time. What comes in between does not take it away: before she drops or moves a plan whose hour lies ahead, she is asked once, and if she does not answer that, the old and the new both hold. But the home only compares words and times, and does not know what she means. With a small model a reminder can come twice, late or, rarely, not at all. What you must not miss belongs into the calendar of your phone as well.

Some things the home decides by simple rules and without a model, and such a rule can be wrong. Bills and alarms among the letters are found by words, so one in other words is not reported to her at all. The language of a voice message is taken from its letters and some common words, so a short text can get the voice of another language. There are voices for Ukrainian, Russian, English, German, French, Spanish and Polish. What is written in another language with Latin letters is read by one of these, so `/voice off` is better there, and what has other letters, as in Greek or Japanese, comes as text. If she writes the same letter twice in one waking, to you, to a housemate or to another home, the second one is not sent. The same call of an MCP server that stands twice in one reply is carried out once. An entry of a calendar that gives no lasting IDs is known by its title, time and place, so one that has moved counts as a new one. And what is the program of a conference is a matter of numbers, see above.

## Testing

From the repository root, activate the virtual environment and install the development dependencies. The collection command shows the test count for your checkout without running the tests.

```bash
python -m pip install -e ".[dev]"
python -m pytest --collect-only -q
python -m pytest -q
```

The Python suite covers the home, memory, providers, integrations, background work and Web UI endpoints. For a smaller check, pass one of these files to `python -m pytest -q`.

| Area | Test file |
|---|---|
| Task progress, retries and recovery | [test_continuity_runtime.py](tests/test_continuity_runtime.py) |
| Owner messages, schedules and archived requests | [test_autonomy_runtime.py](tests/test_autonomy_runtime.py) |
| Delegating jobs to external programs | [test_cli_agents.py](tests/test_cli_agents.py) |
| Social visits and memory attribution | [test_social_visits_and_attribution.py](tests/test_social_visits_and_attribution.py) |
| Monitors, proactive waking and approvals | [test_monitors_proactive_approvals.py](tests/test_monitors_proactive_approvals.py) |
| Timeouts while reading streamed replies | [test_sse_deadline_watchdog.py](tests/test_sse_deadline_watchdog.py) |

Run `python -m pytest -q tests/test_cli_agents.py` to focus on delegation. These tests use local stand-ins for external programs. They do not require a paid agent account. One recovery check requires Linux `/proc`.

**Browser checks run separately.** With Node.js and npm installed, run these commands from the repository root on macOS or Linux. They install the Node package `playwright` under the ignored virtual environment and use Chromium. The resident’s optional browser tool uses the separate Python package.

```bash
npm install --prefix .venv/ui-tests --no-save --package-lock=false playwright
.venv/ui-tests/node_modules/.bin/playwright install chromium
NODE_PATH="$PWD/.venv/ui-tests/node_modules" node --test tests/resident_ui.test.js
```

---

## Deployment (Linux VPS, Mac mini & Android Termux)

For a full production setup (OS dependencies, SSH hardening, `faster-whisper` vs `mlx-whisper` voice STT, headless ChatGPT OAuth direct paste, Tailscale hybrid failover, `systemd` / macOS `LaunchAgent` / Android Termux keepalive daemon, pausing and resuming for updates, and verification checklist), see **[docs/DEPLOY_VPS.md](docs/DEPLOY_VPS.md)**.

---

## License

MIT
