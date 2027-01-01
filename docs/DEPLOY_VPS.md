# Deploying Anima (Linux VPS & Mac mini Runbook)

Use this guide to install Anima on a Linux VPS or a Mac mini and keep the same home across restarts. For an existing installation, jump to [agent setup](#7a-agent-clis-on-a-server-optional), [verification](#8-post-deploy-verification-checklist), [updates](#9-updating-a-running-home) or [recovery](#9a-going-back-to-a-daily-copy).

---

## 1. System Dependencies

### Linux VPS (Ubuntu / Debian)
```bash
sudo apt update && sudo apt install -y python3 python3-venv python3-pip git ffmpeg curl poppler-utils
```
- **Python 3.10+** is required (`python3 --version`).
- **`ffmpeg`** is required for local voice-message decoding (Telegram `.ogg` → Whisper) and single-file remuxing of extra-long `OGG_OPUS` voice notes.
- **`poppler-utils`** (`pdftoppm` / `pdftotext`, or `pkg install poppler` on Android Termux / `brew install poppler` on macOS) enables visual PDF page rendering for the previews of PDFs that come by Telegram or mail and for `room_file(action="view_page")`.
- **RAM / CPU:** ~60 MB RAM for Anima core; **2 vCPU / 2 GB RAM** recommended if running local CPU speech-to-text (`faster-whisper`).

### Mac mini / macOS (Apple Silicon)
- **Python 3.10+** (Homebrew `python3` recommended)
- Optional: **[Splash](https://github.com/incoai/splash)** (Apple Silicon), **Unsloth Studio**, or **Ollama** for local open-weight models (32–64 GB RAM recommended for 27B–35B models + LoRA training).

---

## 2. Clone & Install

**On a server**, give Anima a user of its own first, so that Server Mode stays apart from root:

```bash
sudo useradd -m -s /bin/bash anima
```

Everything that follows is done as this user (`sudo -iu anima`, or over SSH with a key as in section 7), except the lines with `sudo`, which are for your own account.

**On a Mac**, first type `setopt interactive_comments` in the Terminal. Without it zsh takes the lines with `#` in these blocks for commands. They do no harm, but each of them is answered with an error.

**Where the home lives:** its database, rooms and settings are kept in `~/.local/share/anima/home`, on a Mac in `~/Library/Application Support/Anima/home`. This guide uses `~/anima-home` on a server. Choose it before the first `anima` command: put this line at the very beginning of `~/.bashrc`, where commands over SSH find it, too, and log in again. In `.env` it has no effect. On a Mac leave it out and keep the usual folder, as the service of section 6 does not know of it.

```bash
export ANIMA_HOME="$HOME/anima-home"
```

Then install:

```bash
git clone https://github.com/VDei/Anima.git
cd Anima
git config user.name Anima && git config user.email anima@localhost
python3 -m venv .venv
source .venv/bin/activate
pip install --upgrade pip
pip install -e .
```

The line with `git config` is for the edits that a resident makes to her own code with `self_code`: each of them is a commit.

`anima` is known only in the Terminal window in which you have typed the line with `activate`. In each new one type `cd ~/Anima && source .venv/bin/activate` first, or add it to your shell once and for all, as the point about `PATH` in section 7 shows for a server. On a Mac this is `echo 'export PATH="$PATH:$HOME/Anima/.venv/bin"' >> ~/.zshrc`. At the end of the list, so that `python3` and `pip3` stay your own.

### Optional Voice Speech-to-Text (STT) Packages
Anima's Telegram bridge automatically tries STT backends in this priority order:
1. `mlx_whisper` *(Apple Silicon GPU — fastest & free on Mac)*
2. `GROQ_API_KEY` *(Groq `whisper-large-v3-turbo` — sub-second, free tier, zero VPS CPU/RAM load)*
3. `faster-whisper` *(CPU int8 — free & private on Linux VPS)*
4. `whisper` CLI
5. `GEMINI_API_KEY` *(Gemini native audio — zero VPS CPU load)*
6. `OPENAI_API_KEY` *(OpenAI transcription — zero VPS CPU load)*

Install the one matching your host:

- **Fastest zero-CPU option on any VPS or Android phone:** set `GROQ_API_KEY` in `.env` (or **Web UI → Settings**).
- **On Linux VPS (free local CPU STT):**
  ```bash
  pip install faster-whisper
  ```
- **On macOS Apple Silicon (free local Metal GPU STT):**
  ```bash
  pip install mlx-whisper imageio-ffmpeg
  ```
- **Speaking rate & voice commands:** use `/voice rate <0.25..2.0>` (or Web UI **Settings → Speaking Rate**) and `/voice <VoiceName>` (e.g. `Leda`, `Aoede`, `Kore`). Installing `ffmpeg` also enables seamless single-file remuxing for extra-long `OGG_OPUS` voice notes (otherwise Anima delivers every part sequentially without truncation).

### Optional Browser for Pages with JavaScript
`pip install playwright && playwright install chromium`, in the `.venv` of the home and as the user of the home. On a server Chromium also needs some packages of the system. Install them from your own account with `sudo /home/anima/Anima/.venv/bin/playwright install-deps chromium`. Then start the home again, and she has the tool `browser`. If the browser is to run on another computer, install it there instead and start `anima browser-bridge` there. It listens only on that computer itself, so open it inside your tailnet with `tailscale serve --bg --tcp 8426 tcp://127.0.0.1:8426`, and enter `http://<TAILSCALE_IP>:8426` and its token as in section 3.

### Optional Dev / PDF / Self-Test / LoRA / GUI Dependencies
- **`pypdf`** (recommended for full PDF text extraction, filled-in forms, remarks, the addresses of links and visual page detection alongside `poppler-utils`; `pip install "pypdf[crypto]"` also reads encrypted PDFs that open without a password):
  ```bash
  pip install pypdf
  ```
- **`pytest`** (recommended for `server_mode` automatic test-gated rollback, and needed for the tests in sections 8 and 9):
  ```bash
  python -m pip install -e ".[dev]"
  ```
- **Automated LoRA training on Apple Silicon (`anima train-lora`):**
  ```bash
  pip install mlx-lm
  ```
- **Computer Use (GUI screen & input control + DeskDive MCP + Remote Mac Bridge):** What she types on a Mac goes through its clipboard. Text that you have copied is there again afterwards, but a picture, a file or the format of a text is not.
  - **macOS (local or Remote Mac Bridge):** works with zero third-party packages out of the box (native `screencapture`, `sips`, CoreGraphics, AppleScript), **or automatically upgrades to [DeskDive](https://github.com/lymvista/DeskDive)** (`<6 ms` `ScreenCaptureKit` capture, click-through HUD, instant mouse-move pause, and destructive-click confirmation) if the `deskdive` binary is installed (`backend = auto`). Grant your Terminal / `deskdive` binary **Screen Recording** and **Accessibility** permissions once in *System Settings → Privacy & Security*.
  - **Remote Mac Control from a headless VPS / Android phone:** run `anima computer-bridge` on your Mac (`127.0.0.1:8425`), expose it strictly inside Tailscale (`tailscale serve --bg --tcp 8425 tcp://127.0.0.1:8425`), and set `COMPUTER_USE_TOKEN` + `anima computer remote http://<MAC_TAILSCALE_IP>:8425` + `anima computer mode ask` on the VPS/phone.
  - **Linux Desktop / X11 VM:** install `scrot` and `xdotool`:
    ```bash
    sudo apt install -y scrot xdotool
    ```
  - On a headless Linux VPS without a desktop (and without a remote Mac bridge), disable GUI mode cleanly:
    ```bash
    anima computer mode off
    ```
- **Semantic Vector Embeddings (optional):** set `embedding_model` in Settings or `config.json` to `ollama:nomic-embed-text` (local, free) or `gemini:gemini-embedding-2` (cloud) to blend dense semantic recall with FTS5 + trigram matching. Memories from before follow in the background, some at each heartbeat. A cloud model receives all of them, and with each waking also your new letters and the alerts that wait, to look for memories about them.

---

## 6a. One-Command 24/7 Service Installer (Quickest)

Check `ANIMA_HOME` in this shell before installing. To preview the user service, run `anima service install --mode ui --dry-run`. To install and start it, run the following command as the user of the home.

```bash
anima service install --mode ui
```

On a Mac this is a LaunchAgent, on Linux a systemd service of your user. It runs the page, Telegram and the background pulse. `--mode run` leaves out the page. Add `--dry-run` to see the generated file first. `anima service status` says whether the service runs, and `anima service uninstall` removes it. If you type the command once more, it writes the file anew. It keeps the variables that you have added to the environment there (`Environment=` and `EnvironmentFile=`, on a Mac `EnvironmentVariables`), and names them.

The service does not see the variables of your shell. A key that you have only exported there belongs into `.env` (see section 3) or into the settings of the page. The command names such keys, except those that only an MCP server or a single peer gets.

The service is for the home of the shell that installs it, see `ANIMA_HOME` in section 2. Each user can have one such service. If it runs another home already, the command says so and changes nothing. If another user of this computer has such a service, too, the page of your home needs a port of its own: before you install the service, set `ui_port` in the `config.json` of your home (`anima init` makes it) to another number, for example 8421.

On a Mac the service runs only while you are logged in and the Mac is awake. For a Mac that should come back by itself, switch on automatic login (not possible with FileVault), "Prevent automatic sleeping when the display is off" and "Start up automatically after a power failure" in the System Settings.

On Linux this is a service of your own user, so `systemctl --user` needs a login session. Log in over SSH as that user. After `su - anima` or `sudo -iu anima` the command reports "Failed to connect to bus". So that the service starts with the server and stays when you log out, run once:

```bash
sudo loginctl enable-linger anima
```

Here `anima` is the user that runs Anima.

Most servers run in UTC. The daily briefing, the quiet hours and the times that she reads follow the clock of the server until you set **Settings → Timezone (IANA)**, for example `Europe/Kyiv`.

---

## 3. Environment Variables (`.env`)

Open **Settings → Connections** through your private, protected connection to Anima. You can add, test and replace supported keys there. Keys, app passwords and tokens saved here are encrypted on the host. Removing a saved key makes any external fallback active again.

### Direct sign-in on a remote home

Open [Connections](../README.md#2-connect-services-optional) over private HTTPS, or use a tunnel that exposes the home on your own browser’s localhost. Sign-in uses the origin of the open page. The provider redirects your browser back to the same origin under /connect/return/. Keep that path behind your existing access controls. Ensure the proxy preserves the request origin, forwards the callback and omits the callback query from access logs. The browser needs to reach the home. The provider needs no inbound network access to the VPS.

For Google Workspace, copy the exact redirect URI displayed by the wizard into your Google web client. If the public-facing host or port changes, update the registered URI too. Anima handles each grant directly. Keep the original tab open while signing in. The wizard retries interrupted status checks. A pending sign-in expires after ten minutes or on restart. To renew access later, open the service in **Connections** and choose **Sign in again**. If a provider rejects the chosen address, use a supported localhost or HTTPS origin.

The host needs outbound HTTPS to each chosen service and its authorization endpoints. Only an explicit registry request contacts registry.modelcontextprotocol.io. Local presets and direct URL entry keep working when the registry is unavailable.

### Credential storage

Run the service and CLI as the **same OS user**. Anima writes encrypted records under `.credentials/` in the home and references in `config.json` and `chatgpt_auth.json`. The connector catalog uses the same key for encrypted access records and pending Google continuation data in the home database. Back up the database along with the credential files. Each settings document migrates on its next save. Keep older plaintext backups private. The service needs the same encryption key after a restart. Choose the key source before the first save.

- **macOS and Windows** use the current account’s Keychain or Credential Manager. If a background service cannot access it, arrange access as that user or configure a file before creating any encrypted records.
- **Linux** creates `~/.config/anima/vault.key` automatically (mode `0600`). A different login or `HOME` may select a different key.
- **Explicit file**. Set `ANIMA_SECRET_KEY_FILE` to an absolute path in both the service environment and the CLI shell. This takes priority over all other sources. The service installer copies the path from the shell on first installation and retains existing settings on reinstall. Keep the file outside the home and repository, owned by the service user, mode `0600` or `0400`. For a new installation, run the following once as the service user from the checkout. It refuses to overwrite an existing file.

```bash
.venv/bin/python - <<'PY'
from pathlib import Path
from cryptography.fernet import Fernet
import os
path = Path.home() / ".config" / "anima" / "service.key"
path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
with os.fdopen(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "wb") as stream:
    stream.write(Fernet.generate_key() + b"\n")
PY
export ANIMA_SECRET_KEY_FILE="$HOME/.config/anima/service.key"
```

- **systemd**. If your unit uses encrypted credentials, supply the same key as `anima.key` with `LoadCredentialEncrypted=anima.key:/absolute/path/to/anima.key.cred` in a `[Service]` drop-in. Leave `ANIMA_SECRET_KEY_FILE` unset when generating this unit. If the CLI shell needs its own path, add `UnsetEnvironment=ANIMA_SECRET_KEY_FILE` to the service drop-in. Anima reads the decrypted file from `CREDENTIALS_DIRECTORY` when no explicit key file is set. Use the same key for administrative CLI commands. Do not generate a second key during an upgrade.

**Backups and recovery.** Stop writers before making a consistent copy of the home, including both JSON files and the hidden `.credentials/` directory. Keep a recoverable copy of the matching key separately. Restore the matching set together. Do not replace a missing key with a new one. If the key or record cannot be read, fix the account, path or permissions, or restore the matching backup. A database-only backup cannot restore credentials. External `.env` values, calendar links, custom URLs and third-party CLI sessions remain outside this store. Processes with the same account privileges can still use saved credentials.

### Environment-managed keys

For environment-managed keys, create `/path/to/Anima/.env` with permissions `0600`. Git ignores this file. Remove any saved override in **Connections** before rotating a key here. Uncomment the entries you use.

```bash
# --- Telegram Bot (from @BotFather) ---
#TELEGRAM_BOT_TOKEN=123456789:AAH...

# --- Google Cloud TTS (Chirp 3 HD, 1M free chars/mo per account) ---
# Anima enforces a 900,000 chars/month cap per key and rotates automatically ($0/mo). Each home counts for itself, so two homes need two keys.
#GOOGLE_TTS_API_KEY=AIza...
#GOOGLE_TTS_API_KEY_2=AIza...

# --- TypeSafe Jev API (Small home animals) ---
#TYPESAFE_API_KEY=ts_...

# --- Local Unsloth Studio (Mac / Tailscale) ---
# Local Splash (optional; only if --api-key is enabled)
#SPLASH_API_KEY=...
#UNSLOTH_API_KEY=sk-unsloth-...

# --- Optional Cloud LLM / STT Keys ---
#GROQ_API_KEY=gsk_...
#GEMINI_API_KEY=AIza...
#ANTHROPIC_API_KEY=sk-ant-...
#OPENAI_API_KEY=sk-...
#OPENROUTER_API_KEY=sk-or-...

# --- Optional: GitHub (private repositories and notifications) ---
#GITHUB_TOKEN=ghp_...

# --- Optional: App password for the mailbox in Settings -> Connections -> Email ---
#ANIMA_EMAIL_PASSWORD=...

# --- Optional: Web Search (Private SearXNG + Tavily AI Search/Extract) ---
#SEARXNG_URL=http://127.0.0.1:8880
#TAVILY_API_KEY=tvly-...

# --- Optional: Headless Playwright Browser Bridge ---
#BROWSER_BRIDGE_URL=http://127.0.0.1:8426
#BROWSER_BRIDGE_TOKEN=your-random-hex-token

# --- Optional: Remote Mac Computer Use Bridge Token ---
# Shared Bearer token between `anima computer-bridge` (Mac) and VPS/Android Anima
#COMPUTER_USE_TOKEN=your-random-hex-token
```

**Behind a proxy:** set `HTTPS_PROXY`, `HTTP_PROXY` and `NO_PROXY` in the environment of the process (in the service unit, see section 6, or in the file that `anima service install` has written, see section 6a). In `.env` they have no effect. Local, LAN and Tailscale addresses are always reached directly. If only the proxy can look up outside names, add `ANIMA_PROXY_DNS=1` next to them. An MCP server that the home starts gets only the variables that are named for it, so name `HTTPS_PROXY` and `NO_PROXY` there as well if it needs the proxy.

---

## 4. Connecting ChatGPT / Codex Subscription on a Headless VPS

In the protected Web UI, open **Settings → Connections → ChatGPT → Connect**. Follow the verification link in your browser. If the browser cannot reach the local return address after sign-in, expand **Using another device?** in the same Anima window, paste the complete return URL and press **Finish sign-in**. Only the current sign-in attempt can accept that link. Keep it private. Wait for the connected status before closing the window.

You can also sign in from the VPS terminal using either method below.

### Option A: Direct Callback URL Paste (Fastest, Zero Tunnel)
1. On the VPS:
   ```bash
   cd ~/Anima && source .venv/bin/activate
   anima chatgpt connect --no-browser
   ```
2. Open the printed `https://auth.openai.com/...` URL in your laptop browser and sign in.
3. Your browser will redirect to `http://127.0.0.1:.../auth/callback?code=...` (the page will say "can't connect" — that's expected).
4. Copy the **full URL from your browser's address bar**, paste it straight into the VPS terminal, and press **Enter** — Anima exchanges the code and saves the encrypted tokens with references in `chatgpt_auth.json` (`0600`). Tokens refresh automatically.
5. Check the exact live models unlocked on your subscription:
   ```bash
   anima chatgpt models
   ```

### Option B: Automatic Callback via SSH Tunnel
1. Open an SSH tunnel forwarding port `1455` from your laptop to the VPS:
   ```bash
   ssh -L 1455:127.0.0.1:1455 anima_vps
   ```
2. Run `anima chatgpt connect --no-browser` and sign in via your laptop browser — the callback completes automatically.

---

## 5. Hybrid Dual-Circuit Setup (24/7 VPS + Local Mac over Tailscale)

Run Anima 24/7 on a cloud VPS while automatically using your Mac's local uncensored models whenever your Mac is awake (for everyday background/dream turns and automatic recovery if a cloud model refuses in plain text due to policy censorship):

1. **On your Mac:**
   - Enable **Tailscale** (with *Allow incoming connections* and *Launch at login* checked).
   - Note your Mac's private Tailscale IP (`<MAC_TAILSCALE_IP>`, e.g. `100.x.y.z`).
   - If **Splash** listens on `127.0.0.1:8000` (start it with `--allowed-host <MAC_TAILSCALE_IP>` so Splash accepts requests addressed to your Tailscale IP) and/or **Unsloth Studio** listens on `127.0.0.1:8888`, expose them **strictly inside your private Tailnet** (never exposed to Wi-Fi or the public internet; survives reboots):
     ```bash
     tailscale serve --bg --tcp 8000 tcp://127.0.0.1:8000
     tailscale serve --bg --tcp 8888 tcp://127.0.0.1:8888
     ```
2. **On the Linux VPS:**
   ```bash
   curl -fsSL https://tailscale.com/install.sh | sudo sh
   sudo apt install -y ufw  # the firewall that section 7 switches on
   sudo ufw allow in on tailscale0
   sudo tailscale up --hostname=anima-vps
   ```
   Open the printed Tailscale login link in your browser to authorize the VPS. The key of a machine runs out after 180 days, and then the home reaches neither the models on your Mac nor other homes. So choose **Disable key expiry** in the menu of both machines in the Tailscale admin console.
3. **Point Anima's `splash` and/or `unsloth` providers to your Mac's Tailscale IP** in the `config.json` of the home, in place of the entry `"providers"` that stands there already (or via Web UI **Settings → Splash Base URL / Unsloth Base URL**):
   ```json
   "providers": {
     "splash": {
       "base_url": "http://<MAC_TAILSCALE_IP>:8000/v1"
     },
     "unsloth": {
       "base_url": "http://<MAC_TAILSCALE_IP>:8888/v1"
     }
   }
   ```
   Verify discovery from the VPS: `anima models`.
4. **Configure the 3 model circuits:**
   ```bash
   # Example A — Local-first on Splash (130K context) with cloud backup when Mac sleeps:
   anima model splash:auto --all
   anima model --role background splash:auto --all
   anima model --role fallback chatgpt:gpt-6.2-sol --all

   # Example B — Cloud primary (with optional @effort suffix) + Unsloth / Splash background & refusal fallback:
   # anima model chatgpt:gpt-6.2-sol@high --all
   # anima model --role background unsloth:auto --all
   # anima model --role fallback unsloth:auto --all
   ```

---

## 5a. Remote Mac GUI Control (`DeskDive MCP` + `anima computer-bridge`)

Let a 24/7 VPS or Android Anima politely request temporary GUI access to your Mac — while keeping full human-in-the-loop safety (`mode = ask`, Telegram/Web UI approval, instant DeskDive mouse-move pause, and Tailscale-only encryption):

1. **Install [DeskDive](https://github.com/lymvista/DeskDive) on your Mac (optional but recommended):**
   ```bash
   curl -fsSL https://raw.githubusercontent.com/lymvista/DeskDive/main/scripts/install.sh | sh
   deskdive --version
   ```
   Grant **Screen Recording** and **Accessibility** permissions in *System Settings → Privacy & Security* to your Terminal / `deskdive` binary (or the Python binary running `anima computer-bridge`). If `deskdive` is absent or does not start, Anima seamlessly falls back to pure-stdlib macOS `screencapture` + CoreGraphics + AppleScript. What DeskDive declines, for example while you move the mouse, is not done in another way; `anima computer backend native` goes without DeskDive, also in a bridge that is already running.

2. **Generate a strong shared Bearer token & run the bridge on your Mac:**
   ```bash
   # Generate a 32-byte random token and save as COMPUTER_USE_TOKEN in .env on both Mac and VPS/Android
   python3 -c "import secrets; print(secrets.token_hex(32))"

   # Start the local authenticated bridge (binds strictly to 127.0.0.1:8425)
   anima computer-bridge --host 127.0.0.1 --port 8425
   ```
   *(For 24/7 background availability on your Mac, run `anima computer-bridge` inside a macOS `LaunchAgent` plist.)*

3. **Expose port `8425` strictly inside your private Tailnet:**
   ```bash
   tailscale serve --bg --tcp 8425 tcp://127.0.0.1:8425
   ```
   *(For an Android Termux device behind NAT where outbound Tailscale isn't direct, add `-R 127.0.0.1:8425:127.0.0.1:8425` to your existing reverse SSH tunnel and point Termux to `http://127.0.0.1:8425`.)*

4. **Connect the VPS / Android Anima to your Mac bridge:**
   ```bash
   # Ensure COMPUTER_USE_TOKEN is in .env on the VPS/Android host, then:
   anima computer remote http://<MAC_TAILSCALE_IP>:8425
   anima computer mode ask
   anima computer status
   ```
   Whenever the being wants to look at your screen or help in an app, she calls `computer_use(action="request_access", reason=...)`. You approve for N minutes via `/allow_computer 30` in Telegram (or the Web UI banner) and can revoke with `/revoke_computer`. Moving your mouse only makes DeskDive pause: the permission holds, and she can go on after you have pressed **Resume** on the display of DeskDive. Before version 0.4.0 of DeskDive she can also end the pause herself with `session_resume`, although she is told to ask you before. The bot carries out one message after the other. **Revoke** on the page and `anima computer revoke` act at once. Only a text that the bridge has got already is typed to its end. Give this command to the home that controls the Mac. On the Mac itself it concerns only a home that lives there. To stop the bridge, end `anima computer-bridge` with Ctrl+C. When your Mac is asleep, Anima detects the unreachable port in `1.5s` and reports cleanly that your Mac bridge is offline.

---

## 6. Running 24/7 as a System Service

With `--existing` a service starts only a home that is there, so that it does not begin a new one while the disk of the home is missing. Make the home first: `anima init`. If it is there already, this changes nothing.

### Linux (`systemd`)
Create `/etc/systemd/system/anima.service` for the user of section 2. Use this or the service of section 6a, but not both:

```ini
[Unit]
Description=Anima Autonomous Home
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=anima
WorkingDirectory=/home/anima/Anima
Environment=ANIMA_HOME=/home/anima/anima-home
Environment=HF_HUB_DISABLE_XET=1
# Where MCP servers (npx, uvx), ffmpeg and pdftotext are found: the output of `echo $PATH` in a shell of this user
Environment=PATH=/home/anima/.local/bin:/usr/local/bin:/usr/bin:/bin
ExecStart=/home/anima/Anima/.venv/bin/anima run --existing
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
```

Enable and start:
```bash
sudo systemctl daemon-reload
sudo systemctl enable --now anima
sudo journalctl -u anima -f
```

> To open the Web UI safely from your laptop without exposing port `8420` to the public internet, use SSH forwarding (`ssh -L 8420:127.0.0.1:8420 anima@vps`) and run `anima ui --no-browser --existing` instead of `anima run --existing` in `ExecStart`, or reach `127.0.0.1:8420` through Tailscale. `anima ui` does everything that `anima run` does. The two cannot run beside each other in one home. The page has no password, so every program and every user of this server can open it on `127.0.0.1:8420`. Keep `anima run` if others work on the server too.

### macOS (`LaunchAgent` for Mac mini)
Like the service of section 6a, this one runs only while you are logged in and the Mac is awake. Section 6a names the settings for a Mac that should come back by itself.

Save `~/Library/LaunchAgents/com.anima.home.plist`:

```xml
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>com.anima.home</string>
  <key>ProgramArguments</key>
  <array>
    <string>/Users/YOUR_USER/Anima/.venv/bin/anima</string>
    <string>ui</string>
    <string>--no-browser</string>
    <string>--existing</string>
  </array>
  <key>WorkingDirectory</key><string>/Users/YOUR_USER/Anima</string>
  <key>EnvironmentVariables</key>
  <dict>
    <key>HF_HUB_DISABLE_XET</key><string>1</string>
    <!-- where MCP servers (npx, uvx), ffmpeg and pdftotext are found: the output of `echo $PATH` in the terminal -->
    <key>PATH</key><string>/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin</string>
  </dict>
  <key>StandardOutPath</key><string>/Users/YOUR_USER/Library/Logs/anima.log</string>
  <key>StandardErrorPath</key><string>/Users/YOUR_USER/Library/Logs/anima.log</string>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
</dict>
</plist>
```

Load it:
```bash
launchctl load -w ~/Library/LaunchAgents/com.anima.home.plist
```

---

## 7. Server Mode, SSH Hardening & Safety Checklist

- **Dedicated non-root user & Ed25519 key-only SSH:**
  After this step root cannot log in any more, and the user `anima` cannot use `sudo`. So first make sure that an account of your own can do both. If you only have root, make one: `adduser you && usermod -aG sudo you`. Put your Ed25519 public key into `/home/you/.ssh/authorized_keys`, and into `/home/anima/.ssh/authorized_keys` as well. Try `ssh you@<VPS_IP>` with `sudo -v`, and `ssh anima@<VPS_IP>`, in a second window. Then write `/etc/ssh/sshd_config.d/00-anima-hardening.conf`. The first value that sshd finds counts, and many providers switch password login on in `50-cloud-init.conf`, so rename the file if an earlier version of this guide has called it `99-anima-hardening.conf`:
  ```text
  PermitRootLogin no
  PasswordAuthentication no
  KbdInteractiveAuthentication no
  ChallengeResponseAuthentication no
  PubkeyAuthentication yes
  X11Forwarding no
  MaxAuthTries 3
  ```
  Check it with `sudo sshd -t && sudo sshd -T | grep -i ^passwordauthentication`, which has to say `no`. Then `sudo systemctl reload ssh`.
- **Firewall & brute-force protection:**
  ```bash
  sudo apt install -y ufw fail2ban
  sudo ufw default deny incoming
  sudo ufw default allow outgoing
  sudo ufw allow 22/tcp
  sudo ufw --force enable
  sudo systemctl enable --now fail2ban
  ```
- **Disable unencrypted provider VNC** in your VPS control panel once SSH key access is verified.
- **Convenient local shortcuts (`~/.ssh/config` + `~/.zshrc`):**
  ```text
  Host anima_vps
      HostName <VPS_IP>
      User anima
      IdentityFile ~/.ssh/anima_vps_key
      IdentitiesOnly yes
      ServerAliveInterval 60
      ServerAliveCountMax 3
  ```
  Add `alias anima_vps='ssh anima_vps'` and `alias anima_ui='ssh -L 8420:127.0.0.1:8420 anima_vps'` to `~/.zshrc` for one-word SSH access and secure Web UI tunneling (`http://127.0.0.1:8420`).
- **Convenient VPS shell `PATH` (at the very beginning of `/home/anima/.bashrc`, beside the `ANIMA_HOME` of section 2):**
  ```bash
  export PATH="/home/anima/Anima/.venv/bin:$PATH"
  ```
- **Server Mode:**
  - On a **dedicated VPS / Mac mini**: leave `server_mode` **ON** (the default) so the being can manage dependencies (`run_shell`) and evolve her own code safely (`self_code` with automatic `py_compile`, trial start + `pytest` rollback).
  - On a **personal workstation**: run `anima server-mode off`.
- **Web UI.** Keep the default `127.0.0.1:8420` binding and use the SSH tunnel above. Both `--host` and `ui_host` can change the address. Anyone who can reach the page can operate the home. Telegram uses outbound long-polling.

---

## 7a. Agent CLIs on a Server (Optional)

Delegation requires **Server Mode** and an allowed CLI. The allowed list starts empty. If you have disabled Server Mode on a personal workstation, keep in mind that enabling it also grants shell and self-editing tools. See [the agent comparison](../README.md#agent-clis) before choosing a program.

**1. Choose the account.** Use a dedicated service user such as `anima` from section 2. A CLI may read files available to that user, including the home’s letters and configuration. Give the agent only the intended inputs and use an account with an appropriate spending limit. Never run the home as root. OpenCode requires explicit full access.

**2. Install and sign in.** Open the web UI through the SSH tunnel and follow [Connecting an agent](CLI_AGENT_NOTES.md#connecting-an-agent). CLI setup requests require a loopback connection to the UI server. Keep an access-controlled proxy private. The home stores managed programs and sign-ins under `agent-clis/`. Include that directory in private backups. The service account needs Node.js and npm to install Claude Code, Codex, Qwen Code or OpenCode, and bash and curl for Antigravity.

**Using an existing host profile.** Install the program as that user. The example uses Codex. Run these commands with the home’s virtual environment active and the same `ANIMA_HOME` as the service.

```bash
command -v codex
anima server-mode status
anima cli-agents status
```

For a host installation the CLI’s directory must be on the service’s `PATH`. A program visible to an interactive shell can still be missing from the service. For a manually configured service, see section 6. For the installer from section 6a, use a shell that can find the CLI and reinstall with the original `--mode` during the [maintenance window](#9-updating-a-running-home).

**3. Sign in as the service user.** The home’s `anima chatgpt connect` and the external Codex CLI use separate sign-ins. Check the installed program’s help if its login options differ.

| CLI | Sign in | Where it is kept |
|---|---|---|
| Codex | Run `codex login --device-auth` and follow the instructions in your browser | Service user’s Codex profile |
| Claude Code | `claude`, then `/login`, and paste the code. Or `claude setup-token` on your laptop: put `CLAUDE_CODE_OAUTH_TOKEN=...` into the `.env` of the home and the name into `cli_agents_env` | `~/.claude/.credentials.json`, or `.env` |
| Antigravity | `agy login --no-browser`, and check with `agy login --status` | The keyring of the system. On a server there is often none that is open. If it needs the session bus, put `DBUS_SESSION_BUS_ADDRESS` into `cli_agents_env` |
| Qwen Code | A key in its settings | `~/.qwen/settings.json` |
| OpenCode | `opencode auth login` | `~/.local/share/opencode/` |

`cli_agents_env` in `config.json` contains variable **names**, for example `"cli_agents_env": ["HTTPS_PROXY"]`. Allowed CLIs using the host profile and their children receive the selected values if present. A private profile uses its own credentials. Prefer each CLI’s own sign-in over sharing credentials with other programs.

**4. Check the CLI in an empty directory.** This optional check makes a real request and may consume quota. The subshell keeps your current directory unchanged.

```bash
(
  trial_dir=$(mktemp -d) || exit 1
  cd "$trial_dir" || exit 1
  printf '%s\n' 'Write the word ready.' |
    codex exec --sandbox workspace-write --ignore-user-config --skip-git-repo-check --ephemeral --color never -
)
```

A sandbox error on Linux can indicate a host or container restriction. Check the installed program’s requirements before proceeding. Keep the restricted mode for this check.

**5. Allow just the program you tested.** With Server Mode already on, run the following commands.

```bash
anima cli-agents allow codex
anima cli-agents status
```

The status command checks the current shell’s configuration and executable lookup. To verify the running service, ask the resident in chat to [check a three-row CSV](CLI_AGENT_NOTES.md#delegation-examples). Watch `/tasks` or **Activity**, then check that the resident can read `work/duplicates.csv` and explain why it contains `A17,2`. If the task fails, look at its report and log before retrying.

Use **Activity → Background Subagent Tasks → Cancel** to stop one task. `anima cli-agents deny codex` withdraws that program’s permission, while `anima cli-agents off` withdraws all CLI permissions. These changes also affect running jobs. For an orderly service restart, let the jobs finish using [section 9](#9-updating-a-running-home). A service stop can interrupt them and leave partial reports.

---

## 8. Post-Deploy Verification Checklist

Run these commands from the installed checkout with the service user’s `ANIMA_HOME`. Install the development dependencies from section 2 for the Python checks. The live doctor check contacts the configured model.

```bash
source .venv/bin/activate
python -m pytest -q
anima status
anima server-mode status
anima cli-agents status
anima models
anima doctor --live
```

- Confirm the expected residents, home, pause state and model. Check the service log for startup errors. `anima service status` is useful for installations managed by section 6a.
- Verify that Server Mode and allowed agents match your choices. Server Mode defaults to **on**, including on a Mac. CLI delegation defaults to **off**.
- Investigate test failures before updating a running service. The [testing guide](../README.md#testing) covers the separate browser checks and platform-specific tests.
- If Telegram is configured, run `anima telegram` and check the bot name. If no chat ID is set, pair the bot yourself immediately by sending the first message. Test a voice note if you enabled speech recognition.

---

## 9. Updating a Running Home

Use the service account, its checkout and the same `ANIMA_HOME` as the running service. A documentation-only change needs no service restart. The steps below cover updates to running code.

### Pause and wait

First check the current branch, local modifications and pause state. This example assumes a checkout on `main` tracking `origin/main`.

```bash
cd ~/Anima
git status --short --branch
.venv/bin/anima status
```

If the home is running, hold automatic wakings before changing files. If it was already paused, keep it paused after maintenance. The pause is stored in the home and survives a restart.

```bash
.venv/bin/anima pause && .venv/bin/anima wait-sleep --timeout 300
```

`wait-sleep` checks current work, including resident wakings, background helpers, CLI jobs, email sends, active approval connections and LoRA training. It returns success as soon as the home is idle. It does not reserve an idle period. Avoid starting manual jobs during the update.

**If the wait times out**, leave the service running, inspect the reported work and wait again. Five minutes can be shorter than a CLI task’s allowed runtime. If you cancel maintenance before changing anything, use `.venv/bin/anima resume` only if you introduced the pause. If the service was already stopped, check for any independent jobs before updating. There is no running daemon to finish recovery until you start it.

### Update the checkout

Proceed only after the wait succeeds and you have accounted for any local edits. When upgrading to encrypted credentials, take a private pre-upgrade backup and stop all writers first. Update all programs sharing the same home before starting them again. To roll back, restore the matching pre-upgrade files with the old code. Use the same virtual environment as the service.

```bash
git pull --ff-only && .venv/bin/python -m pip install -e ".[dev]" && .venv/bin/python -m pytest -q
```

If Git refuses to fast-forward, inspect `git status` and `git log --oneline --left-right HEAD...origin/main`. Local commits can include the resident’s `self_code` work. Preserve those changes and reconcile the histories before continuing. If tests fail, investigate or restore the previously working version before restarting. A failed check leaves the pause in place.

### Restart and resume

Use the row for your installation. On macOS and Termux, run the stop command and wait for the service to exit before starting it again. For older service definitions, check [the migration notes](#older-installations) first.

| Service | Restart | Stop | Start | Log |
|---|---|---|---|---|
| Section 6a on Linux (`systemctl --user status anima` knows it) | `systemctl --user restart anima` | `systemctl --user stop anima` | `systemctl --user start anima` | `journalctl --user -u anima` |
| The unit of section 6 (`/etc/systemd/system/anima.service`) | `sudo systemctl restart anima` | `sudo systemctl stop anima` | `sudo systemctl start anima` | `sudo journalctl -u anima` |
| On a Mac, both kinds | stop and start | `launchctl unload ~/Library/LaunchAgents/com.anima.home.plist` | `launchctl load ~/Library/LaunchAgents/com.anima.home.plist` | `service.log` in the home, or `~/Library/Logs/anima.log` with the file of section 6 |
| The phone of section 10 | stop and start | `kill $(cat ~/.termux/anima-daemon.pid)` | `nohup sh ~/.termux/anima-daemon.sh > /dev/null 2>&1 &` | `~/anima-home/service.log` |

Check the service log and run `.venv/bin/anima status`. Confirm that the service is running with the intended home. For an optional one-time message, run `.venv/bin/anima release-note "The home now supports delegated CLI tasks."` before resuming, using a description that matches what actually changed. The note appears on the next natural waking.

**Only if you introduced the pause**, resume the home and check that `Paused` is now `False`.

```bash
.venv/bin/anima resume
.venv/bin/anima status
```

### Older installations

If an older generated service lacks `PATH` or `--existing`, rerun `anima service install` with its original `--mode` in place of the restart. The installer preserves added environment variables. For a manual systemd unit, update the file as in section 6 and run `sudo systemctl daemon-reload` before restarting.

Older MCP servers may have saved relative paths in the directory where the home started. Check each server’s working directory before moving its data. Servers launched from a room use that room. Other servers normally use the home’s `mcp` directory. A command referring to a file relative to the original startup directory, such as `python3 tools/server.py`, can still run there.

On the phone the command ends the home as well only if the script has the line with `trap`. If yours is from an earlier version of this guide, replace it first and end the old home with `pkill -f "anima-home ui"`. If the phone has no `tzdata` yet, type `.venv/bin/pip install tzdata` before the tests, see section 10.

The resident keeps her scheduled wake time across a restart. Work that was already due may run after the pause is lifted. The default waking budget is 50 steps (`max_steps_per_wake`) plus 10 wrap-up steps (`wrapup_steps_per_wake`).

---

## 9a. Going Back to a Daily Copy

Once a day the home copies its database to `backups/`, also while it is paused, and looks whether the copy is sound. It keeps the newest 14 copies. A resident with twenty wakings a day adds about half a gigabyte to the database in a year, and each copy is as large as the database, so leave room for fifteen times that. If there is none for one more copy, the oldest make way, down to two, and if there has been no copy for two days, the primary resident is told. If the database is damaged, the name of the copy ends in `-damaged.db`, the log says so, the primary resident gets an urgent alert, and the bot tells you in Telegram. `anima doctor` then names the newest sound copy. If it is too damaged to be opened, the home does not start, and the page and the bot are silent. Then the log of the service and every command name the database and `anima doctor`. If the database is gone altogether, the home does not start either, because a new life would push out the old copies one day after the other. With `--existing`, which stands in the service files, it also does not begin a new life if the whole folder is empty, for example because the disk with the home is missing. The service then tries again every few seconds until the disk is there. `anima doctor`, `anima status` and the other commands that need a home say that there is none, and do not begin one either. A service from an earlier version gets this option if you type `anima service install` once more. Go back to a copy as the user that runs Anima:

1. Run `anima doctor`. It names the home and the copy.
2. Stop the service with the command from the table in section 9. `anima service status` or `sudo systemctl status anima` must say that it does not run any more: a home that still runs goes on writing into the old database, and these letters are lost.
3. In the folder of the home that `anima doctor` has named, put the damaged database aside and the copy in its place. The files `anima.db-wal` and `anima.db-shm` have to go with it, or they would damage the copy, too:

   ```bash
   cd ~/anima-home
   aside="damaged-$(date +%Y%m%d-%H%M%S)" && mkdir "$aside" && { mv anima.db* "$aside"/; cp backups/anima-20261225-000012.db anima.db; }
   ```
4. Run `anima doctor` again. It should say `[OK] Home database`. Then start the service.

Letters and memories that are newer than the copy are lost, and the Telegram bot names the time of the copy, so that you can send again what still matters. The rooms and the settings stay as they are. What you have decided since then is open again, so reject the requests that were carried out already: an approved mail would go out once more. Monitors, peers and MCP servers that were added since the copy have to be added again, also the monitor that the home makes with your first calendar.

---

## 10. Running on an Android Phone (Termux / Homedroid)

On Termux, install a compatible `cryptography` package and make it available in the virtual environment before starting Anima. Check `.venv/bin/python -c "import cryptography.fernet"` after installation.

1. In Termux (`pkg install python git openssh`), clone and install Anima into `~/Anima/.venv`, type `.venv/bin/pip install tzdata` there, add a small wrapper at `$PREFIX/bin/anima`, and set `ANIMA_HOME="$HOME/anima-home"`. Android has no time zones for Python: without this package every meeting that names one is missing from the calendar, the settings refuse `Europe/Kyiv`, and the tests of section 9 fail.
2. Create an auto-restarting keepalive daemon `~/.termux/anima-daemon.sh`:
   ```sh
   #!/data/data/com.termux/files/usr/bin/sh
   echo $$ > "$HOME/.termux/anima-daemon.pid"
   export ANIMA_HOME="$HOME/anima-home"
   export HF_HUB_DISABLE_XET=1
   cd "$HOME/Anima" || exit 1
   mkdir -p "$ANIMA_HOME"
   trap 'kill "$home" 2>/dev/null; exit 0' TERM INT
   while true; do
     "$HOME/Anima/.venv/bin/anima" --home "$HOME/anima-home" ui --no-browser >> "$HOME/anima-home/service.log" 2>&1 &
     home=$!
     wait "$home"
     sleep 5
   done
   ```
3. Hook `~/.termux/anima-daemon.sh` into `~/.termux/boot/start-server.sh` (alongside `termux-wake-lock` and `sshd`) so Anima survives reboots automatically.
4. *(Important for multiple Anima instances):* Always run `anima chatgpt connect --no-browser` separately on each host rather than copying `chatgpt_auth.json` between servers — OpenAI OAuth refresh tokens rotate on use.
5. *(Optional — link local Mac Splash & Unsloth to Android over Tailscale):* Enable `AllowTcpForwarding yes` in Termux `sshd_config` (keeping `GatewayPorts no` so forwarded ports stay on `127.0.0.1`), add `ClientAliveInterval 15` and `ClientAliveCountMax 2` there, and run a macOS `LaunchAgent` with `ssh -N -o ExitOnForwardFailure=yes -o ServerAliveInterval=30 -R 127.0.0.1:8000:127.0.0.1:8000 -R 127.0.0.1:8888:127.0.0.1:8888 <android_ssh_alias>`. A Mac that falls asleep says goodbye to nobody, but with these two lines its ports `8000`/`8888` close after about half a minute, and Anima fails over to cloud at once; when your Mac wakes, `launchd` reconnects automatically.
