# Deploying Anima (Linux VPS & Mac mini Runbook)

This guide documents every OS dependency, optional Python package, environment variable, service unit, and verification step so either you or an autonomous agent can set up Anima cleanly on a **Linux VPS** or a **Mac mini**.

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
  pip install pytest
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

Instead of manually writing a unit/plist file, you can install and start the user service directly:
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

Create `/path/to/Anima/.env` (`chmod 600 .env`; ignored by git). What stands in the settings counts before `.env`. So enter a renewed key or token where the old one stands, or remove the old one from the `config.json` of the home and restart it. An example, in which you take away the `#` in front of each line that you fill in:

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

# --- Optional: Password of the mailbox from Settings -> Integrations (for Gmail an app password) ---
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

Two easy ways — **no SSH tunnel needed** with the direct-paste flow:

### Option A: Direct Callback URL Paste (Fastest, Zero Tunnel)
1. On the VPS:
   ```bash
   cd ~/Anima && source .venv/bin/activate
   anima chatgpt connect --no-browser
   ```
2. Open the printed `https://auth.openai.com/...` URL in your laptop browser and sign in.
3. Your browser will redirect to `http://127.0.0.1:.../auth/callback?code=...` (the page will say "can't connect" — that's expected).
4. Copy the **full URL from your browser's address bar**, paste it straight into the VPS terminal, and press **Enter** — Anima exchanges the code and saves `chatgpt_auth.json` (`0600`) with automatic token refresh!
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
- **No public Web UI port:** Anima binds strictly to `127.0.0.1:8420` and never needs inbound public ports (Telegram uses outbound long-polling).

---

## 7a. Agent CLIs on a Server (Optional)

Residents can hand larger tasks to Claude Code, Codex, Antigravity, Qwen Code or OpenCode. This is off until you allow it. The [README](../README.md#agent-clis) says what each of them may do.

**1. Think about the user.** The CLI runs as the user of the home. It can read what this user can, and that includes `.env` and the letters of the home, even where it can write only in its own folder. A text in the files that you give it can talk it into something. So:
- Use the separate user `anima` of section 2 and no account of a person. Never run this as root.
- Sign in with an account whose limit you can spare, and set a spending limit there if it is paid by use.
- Allow `--full-access` only on a server that has nothing on it but Anima.

**2. Install it as this user** (`ssh anima@<VPS_IP>`), by the guide of its maker, and look where it is with `command -v codex`. This folder has to stand in the `PATH` of the service (section 6). With section 6a, type `anima service install` once more in a shell that finds the CLI.

**3. Sign in as this user**, without a screen:

| CLI | Sign in | Where it is kept |
|---|---|---|
| Codex | `codex login --device-auth`, and open the address on your laptop. Or copy `~/.codex/auth.json` from a computer where you are signed in | `~/.codex/auth.json` |
| Claude Code | `claude`, then `/login`, and paste the code. Or `claude setup-token` on your laptop: put `CLAUDE_CODE_OAUTH_TOKEN=...` into the `.env` of the home and the name into `cli_agents_env` | `~/.claude/.credentials.json`, or `.env` |
| Antigravity | `agy login --no-browser`, and check with `agy login --status` | The keyring of the system. On a server there is often none that is open. If it needs the session bus, put `DBUS_SESSION_BUS_ADDRESS` into `cli_agents_env` |
| Qwen Code | A key in its settings | `~/.qwen/settings.json` |
| OpenCode | `opencode auth login` | `~/.local/share/opencode/` |

`cli_agents_env` is a list in `config.json`, for example `"cli_agents_env": ["CLAUDE_CODE_OAUTH_TOKEN"]`. The CLI and all that it starts can read these variables, so name only what it needs. A proxy belongs there, too (`HTTPS_PROXY`).

**4. Try it by hand**, in an empty folder:
```bash
mkdir -p /tmp/try && cd /tmp/try && echo "Write the word ready." | codex exec --sandbox workspace-write --skip-git-repo-check -
```
On Linux the sandbox of Codex needs the help of the kernel. If the server does not allow that, as in some containers, the commands of Codex fail with a message about the sandbox. Look into its guide for the setting rather than taking `--full-access`.

**5. Allow it**, and look at the result:
```bash
anima cli-agents allow codex
anima cli-agents            # what is installed and allowed
```
Then ask her to give Codex a small task. `anima cli-agents off` ends running tasks as well.

A task that runs when the service stops or crashes is cut off by systemd together with it. She gets what there is of a report and can start the task again. `anima wait-sleep` (section 9) waits for its end.

---

## 8. Post-Deploy Verification Checklist

```bash
source .venv/bin/activate
pytest -v
anima server-mode status
anima models
anima doctor --live
anima telegram
```

All tests pass. Server Mode is ON on a server and OFF on a personal Mac. `anima models` lists your providers, `anima doctor --live` gets an answer from the configured model, and `anima telegram` names your bot.

Then send `"Hello!"` (and a voice note) to your bot in Telegram. The first message pairs the bot with your chat, whoever writes it, so do not wait with it.

---

## 9. Zero-Interruption Updates ("While Sleeping")

When shipping new features or code updates to a live Anima server, never interrupt a being mid-waking. Follow this sleep-safe release sequence, as the user that runs Anima:

```bash
# Each step only if the one before it has succeeded
cd ~/Anima && git pull --ff-only && .venv/bin/pytest -q

# Wait cleanly until all beings have status='sleeping'
.venv/bin/anima wait-sleep --timeout 300

# Optional: leave a factual one-shot note delivered on their next natural waking
.venv/bin/anima release-note "Added <new ability or improvement> while you slept."
```

If you have stopped the service before, leave out `anima wait-sleep`: nothing runs that it could wait for. What was cut off goes on after the next start, except background tasks: the resident is told and can start them again. So wait for them before you stop the service, if you can.

If git says `Not possible to fast-forward`, a resident has changed her own code with `self_code`, which commits each edit. `git pull --rebase` puts her changes on top of the new version. If git reports a `CONFLICT`, go back to the version that ran before with `git rebase --abort`, and do not restart Anima until then. If git complains about local changes or an index with uncommitted changes, it has refused her commits because it did not know her name: set it as in section 2, then `git commit -am "Edits of self_code"` and pull again.

Then restart while everyone is asleep (scheduled next_wake_at stays completely intact), with the command for your kind of service, and look with `anima status`:

| Service | Restart | Stop | Start | Log |
|---|---|---|---|---|
| Section 6a on Linux (`systemctl --user status anima` knows it) | `systemctl --user restart anima` | `systemctl --user stop anima` | `systemctl --user start anima` | `journalctl --user -u anima` |
| The unit of section 6 (`/etc/systemd/system/anima.service`) | `sudo systemctl restart anima` | `sudo systemctl stop anima` | `sudo systemctl start anima` | `sudo journalctl -u anima` |
| On a Mac, both kinds | stop and start | `launchctl unload ~/Library/LaunchAgents/com.anima.home.plist` | `launchctl load ~/Library/LaunchAgents/com.anima.home.plist` | `service.log` in the home, or `~/Library/Logs/anima.log` with the file of section 6 |
| The phone of section 10 | stop and start | `kill $(cat ~/.termux/anima-daemon.pid)` | `nohup sh ~/.termux/anima-daemon.sh > /dev/null 2>&1 &` | `~/anima-home/service.log` |

If `anima service install` has made your service with an earlier version, type it once more in place of this restart, with the same `--mode`. It keeps the variables that you have added to its file. A service file from before names no `PATH`, and only with it the home finds `npx`, `uvx` and `ffmpeg` where your terminal finds them. If you have written the file yourself, add the `PATH` of section 6, and on Linux run `sudo systemctl daemon-reload` before the restart.

An MCP server that has saved something under a relative name with an earlier build of this branch has it in the folder where the home was started (for a service the program folder). Move the file to where the server runs now: into the room if it is from a room, and else into the folder `mcp` of the home. A server whose command names a file as seen from there, like `python3 tools/server.py`, still runs there, so its files stay.

On the phone the command ends the home as well only if the script has the line with `trap`. If yours is from an earlier version of this guide, replace it first and end the old home with `pkill -f "anima-home ui"`. If the phone has no `tzdata` yet, type `.venv/bin/pip install tzdata` before the tests, see section 10.

When each being wakes up naturally at her own scheduled time, she wakes up with the new code/capabilities active, receives her natural elapsed `Time sense` (sleep duration + time since last creator exchange), and sees the `Updated While You Slept` note once.

Each waking defaults to **`max_steps_per_wake = 50`** plus **`wrapup_steps_per_wake = 10`** extra wrap-up steps (announced automatically at step 50 so deep research always finishes with clean notes and `sleep`).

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

Because Anima has **zero third-party Python runtime dependencies**, it runs natively inside **Termux** on any spare Android phone (~60 MB RAM) with no proot overhead:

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
