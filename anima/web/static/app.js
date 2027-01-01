(() => {
  "use strict";

  const I18N = {
    en: {
      model: "Model",
      settings: "Settings",
      pause: "Pause",
      resume: "Resume",
      residents: "Residents",
      actions: "Actions",
      wake_now: "Wake Now",
      dream_now: "Consolidate Sleep",
      export_lora: "Export LoRA Dataset",
      train_lora: "Train LoRA Adapter",
      nav_integrations_mcp: "Integrations & MCP",
      attach_image: "+ Image",
      image_limit: "Attach up to four images per letter.",
      letter_first: "Send or clear your letter first.",
      letter_below: "A new letter is below.",
      new_letter: "New letter",
      older_letters: "Show older letters",
      image_size: "An image can have up to 8 MB, and all images of a letter together up to 11 MB.",
      name_taken: "“#” exists already. Choose another name, or remove the old entry first.",
      connections: "Connections",
      choose_service: "Choose a service",
      find_service: "Find a service, e.g. Gmail or Claude",
      manage_connections: "Connect a service or check a key",
      app_password: "App password",
      mail_login: "Login (if different from address)",
      email_password_missing: "Add an app password under Connections",
      email_problem_folder: "The mail folder cannot be opened: check its path",
      email_problem_mbox: "The mail folder holds a file with many letters in one (mbox). It needs one file for each letter (Maildir)",
      email_problem_server: "The mail server cannot be reached: check the IMAP host and the network",
      email_problem_certificate: "No secure connection to the mail server is possible. Its certificate may have run out or belong to another name, the port may be wrong, or the clock of this computer",
      email_problem_login: "The mail server refuses the address or the password. Gmail needs an app password",
      email_problem_inbox: "The mail server does not show the inbox",
      email_problem_letters: "A letter in the mailbox cannot be read",
      email_problem_other: "The last look into the mailbox has failed. The log of Anima says why",
      not_added: "One entry is filled in but not added. Add it or clear its fields.",
      slash_commands: "/ Commands",
      chatgpt_title: "ChatGPT or Codex Subscription",
      splash_url: "Splash Base URL",
      splash_key: "Splash Key",
      unsloth_url: "Unsloth Base URL",
      unsloth_key: "Unsloth Key",
      email_address: "Being Email Address",
      email_senders: "Allowed Creator Senders (comma-separated)",
      email_imap: "IMAP Host (host:port if not 993)",
      email_smtp: "SMTP Host (host:port if not 587)",
      email_maildir: "Local Maildir Path (optional offline inbox)",
      github_token: "GitHub Personal Access Token (optional)",
      github_hint: "For notifications GitHub wants a classic token (ghp_…) with the scope notifications.",
      typesafe_key: "TypeSafe Jev Key (Animals API)",
      mcp_name: "Server Name",
      mcp_transport: "Transport",
      mcp_stdio: "stdio (local command / npx / python3)",
      mcp_command: "Command",
      mcp_args: "Arguments (comma-separated)",
      mcp_url: "Endpoint URL",
      mcp_private: "Allow localhost / Tailscale private network URL",
      mcp_env: "Allowed Env Var Keys (comma-separated, never leaks other secrets)",
      mcp_allowed_beings: "Allowed Residents (IDs, comma-separated; blank = all)",
      mcp_social: "Social visit mode (clean bag — no home tools or private chats)",
      mcp_social_badge: "social · clean bag",
      mcp_social_on: "Social: ON",
      mcp_social_off: "Social: OFF",
      mcp_only_beings: "only: #",
      fed_instance: "This Instance Name",
      fed_shared_token: "Shared Federation Token",
      fed_host: "Dedicated Listen Host (Tailscale IP)",
      fed_port: "Dedicated Listen Port",
      peers_connected: "Connected Peers",
      peer_name: "New Peer Name",
      peer_url: "Peer Federation URL",
      peer_add: "Add Peer",
      mon_add: "Add Monitor",
      mon_name: "Monitor Name",
      mon_kind: "Kind",
      mon_http: "Website or address (is it up?)",
      mon_calendar: "Calendar Conflicts & Prep",
      mon_mail: "Email Bills & Security Triage",
      mon_system: "Disk space (and memory on Linux)",
      mon_url: "Address (for a website)",
      mon_changes: "Also tell her when its text changes, for example a price",
      mon_interval: "Interval (minutes)",
      tag_enabled: "Enabled",
      tag_configured: "Configured",
      tag_token: "Token set",
      tag_keyless: "Public keyless",
      mcp_tools: "# tools",
      mcp_sync: "Sync",
      mcp_no_value: "The home has no value for #: set it in .env",
      enable: "Enable",
      disable: "Disable",
      remove: "Remove",
      removed: "Removed",
      added: "Added",
      peer_ping: "Ping",
      peer_online: "online",
      mon_every: "every # min",
      chatgpt_open: "Open the sign-in page",
      mcp_connectors_off: "Connectors are off, so no resident can use these servers. The switch is under Integrations.",
      tts_missing: "Chirp 3 HD: no GOOGLE_TTS_API_KEY configured yet",
      tts_keys: "keys",
      tts_left: "free characters left this month",
      tts_voice: "voice",
      tts_speed: "speed",
      ph_optional: "optional",
      ph_keep: "set or keep existing",
      ph_pairs: "auto-pairs on first message",
      fed_open: "Active", fed_token: "Needs token", fed_off: "Off", fed_closed: "Port not open",
      monitors_of: "Monitors of",
      image_read_error: "Could not read the image. Remove it or try attaching it again.",
      cu_allow: "Allow 30m",
      cu_revoke: "Revoke",
      cu_deny: "Deny",
      cu_mode_label: "Computer Use (GUI Control)",
      cu_mode_ask: "Ask permission — timed approval",
      cu_mode_always: "Always allowed — dedicated Mac/VM",
      cu_mode_off: "Off — GUI control disabled",
      embedding_model_label: "Semantic Embedding Model",
      embedding_model_hint: "A cloud model for embeddings gets all memories, and with each waking your new letters and the alerts that wait.",
      lora_base_label: "LoRA Base Model (mlx-lm)",
      lora_auto_label: "Auto-train personal LoRA monthly",
      lora_hint: "The home saves the LoRA adapter, but does not load it: serve the base model together with it, and choose that server as her model.",
      self_feeds: "Subscribed RSS Feeds",
      lora_train_started: "Training LoRA adapter…",
      lora_train_done: "LoRA adapter trained: ",
      cu_granted_toast: "Computer Use granted",
      cu_revoked_toast: "Computer Use revoked",
      cu_denied_toast: "Computer Use denied",
      tab_letters: "Letters",
      tab_activity: "Activity",
      tab_mind: "Mind & Self",
      tab_notes: "Notes",
      tab_positions: "Beliefs & Memory",
      tab_journal: "Journal",
      tab_animals: "Animals",
      tab_room: "Room",
      role_primary: "Primary (Chat)",
      role_background: "Background & Dream",
      role_fallback: "Auto-Failover",
      background_hint: "The background model is for her own wakings and dreams. It reads your last letters for that, and answers them if neither of the other two can.",
      clear: "Clear",
      connect: "Connect",
      disconnect: "Disconnect",
      chatgpt_connected: "✓ Connected",
      chatgpt_needed: "connect ChatGPT above first",
      chatgpt_plan_disabled: "⚠ Signed in, but ChatGPT plan usage permission is not enabled. Reconnect to grant access.",
      chatgpt_revoke_unconfirmed: "⚠ Disconnected locally, but remote revocation was not confirmed. Check ChatGPT Settings → Usage (https://chatgpt.com/settings/usage).",
      chatgpt_waiting: "Waiting for browser verification…",
      chatgpt_idle: "Sign in through your browser. If Anima runs on another device, follow the link after you press Connect.",
      chatgpt_remote: "Using another device?",
      chatgpt_redirect_hint: "If the browser cannot open 127.0.0.1 after sign-in, paste the complete return URL here. Keep this link private.",
      chatgpt_finish: "Finish sign-in",
      no_animals: "No animals in the home yet. Only a being decides whether to adopt one and which species to choose.",
      animals_engine_jev: "Jev API (a key is set)",
      animals_engine_rule: "Local instinct rules (add TypeSafe Jev key in Settings to enable Jev API)",
      send: "Send",
      composer_placeholder: "Write a message… or type / for commands",
      composer_hint: "Enter to send · Shift+Enter newline · /model · /briefing",
      model_dialog_title: "Switch Language Model",
      model_dialog_desc: "Personality, memory, and identity remain intact when switching models.",
      local_models: "Local Models (Splash / Unsloth / Ollama / LM Studio)",
      cloud_presets: "Cloud Providers",
      refresh: "Refresh",
      custom_model_label: "Custom model spec (provider:model@effort)",
      apply: "Apply",
      apply_all_beings: "Apply to all beings in this home",
      settings_title: "Home Settings & Connections",
      settings_subtitle: "Configure autonomy, models, integrations, MCP servers, Tailscale peers, and monitors.",
      settings_local_note: "Keys and passwords are encrypted on this host",
      snav_general: "General & Partner",
      snav_models: "Models & Voice",
      snav_integrations: "Integrations",
      snav_mcp: "MCP Servers",
      snav_federation: "Federation",
      snav_monitors: "Monitors",
      capabilities_heading: "Core Capabilities & Appearance",
      voice_memory_heading: "Voice, Speech & Memory Growth",
      int_calendar_title: "Calendar & External Connectors",
      int_email_title: "Dedicated Email Channel & Triage",
      int_github_tg_title: "GitHub, Telegram & Animals",
      mcp_connected_title: "Connected MCP Servers",
      mcp_hint: "Beings can also propose new MCP servers via /approve",
      mcp_pages_hint: "Through a server that opens web pages every resident can read this page with all letters, and with a browser also decide on it. A server that can write in a folder that holds the home can change every switch.",
      mcp_add_title: "Add MCP Server (stdio or HTTP)",
      mcp_connect_btn: "Add & Sync Tools",
      fed_heading: "Cross-Instance Federation",
      theme_label: "Appearance Theme",
      theme_auto: "Auto (System)",
      theme_light: "Warm Alabaster (Light)",
      theme_dark: "Deep Obsidian (Dark)",
      user_timezone_label: "Timezone (IANA)",
      quiet_start_label: "Quiet Hours Start (0–23)",
      quiet_end_label: "Quiet Hours End (0–23)",
      cal_urls_label: "Calendar ICS URLs (one per line)",
      cal_paths_label: "Local .ics Files (one per line)",
      cal_cli_label: "Optional Calendar CLI Command",
      cal_cli_hint: "Reminders need a command that prints iCalendar data (.ics). Other text can only be read.",
      email_senders_hint: "Letters from the allowed senders count as yours, unless your mail provider marks them as forged (dmarc=fail). Before anything that cannot be undone she asks once more.",
      enable_email_channel: "Creator Email Forwarding",
      enable_email_triage: "Bills & Security Triage",
      enable_web: "Web Search & Public Page Reading",
      enable_server_mode: "Server Mode (Shell & Test-Gated Self-Code)",
      cli_agents_label: "Agent CLIs for Background Tasks (needs Server Mode; empty = off)",
      tts_mode_label: "Telegram Voice Mode (Chirp 3 HD)",
      tts_mode_auto: "Auto — her choice or voice replies",
      tts_mode_always: "Always — voice on every reply",
      tts_mode_off: "Off — text only in Telegram",
      tts_rate_label: "Speaking Rate (0.25–2.0)",
      listen: "▶ Listen",
      playing: "■ Stop",
      tavily_key: "Tavily API Key",
      groq_key: "Groq API Key (Whisper v3 Turbo STT)",
      api_keys_heading: "Local Servers & Cloud Provider Keys",
      telegram_heading: "Telegram Bot",
      tg_token: "Telegram Bot Token",
      tg_chat: "Telegram Chat ID",
      tg_first: "Whoever writes to the bot first is taken for you and gets the letters that wait. So write to it right after the setup, or enter your chat ID.",
      tg_refused: "⚠ Telegram hands out no messages to this bot. If it says 401 or 404, the token is wrong",
      tg_stranger: "⚠ The bot gets messages from another chat than the one above: {id}. If you see your name there, enter the number before it here.",
      save: "Save Changes",
      status_event_waiting: "waiting for event",
      status_sleeping: "sleeping",
      status_awake: "awake",
      status_dreaming: "dreaming",
      state_done: "done",
      state_running: "running",
      state_failed: "failed",
      state_interrupted: "interrupted",
      state_queued: "queued",
      state_cancelled: "cancelled",
      state_pending: "waiting",
      state_approved: "approved",
      state_rejected: "rejected",
      state_sending: "sending",
      state_executed: "executed",
      state_delivery_unknown: "delivery unknown",
      state_proposed: "proposed",
      state_accepted: "accepted",
      state_declined: "declined",
      status_paused: "paused",
      no_messages: "No letters yet. Start a conversation, pitch an idea to stress-test, or trigger a morning briefing.",
      no_notes: "No personal notes written yet.",
      no_positions: "No recorded beliefs yet.",
      no_memories: "No saved memories yet.",
      no_episodes: "No wake episodes yet.",
      no_room_files: "Her personal room has no files yet.",
      older_files: "Older files that are not listed here",
      file_cut: "The file is longer. Shown are its first",
      pictures_lost: "The page was loaded anew, and these pictures are no longer attached. Add them again:",
      older_entries: "Older ones that are not listed here",
      no_local_models: "No running local server detected right now (start Splash, Unsloth Studio, Ollama, or LM Studio and click Refresh).",
      creator: "You",
      system: "Home",
      self_who: "Who I Am",
      self_voice: "Voice & Style",
      self_values: "Values",
      self_rules: "Own Rules",
      self_inclinations: "Innate Inclinations",
      self_threads: "Active Threads",
      self_anchors: "Voice Anchors",
      self_languages: "Languages",
      self_relationships: "Relationships",
      positions_heading: "Considered Positions",
      mental_models_heading: "Living Mental Models",
      memories_heading: "Immutable Memories",
      versions: "Previous versions",
      whole_note: "Whole note, characters",
      inner_thought: "Inner thought",
      tool_call: "Tool",
      connected: "Home alive · listening",
      home_paused: "Home paused: letters wait until you press Resume",
      waking_now: "Thinking…",
      model_switched: "Model switched to ",
      saved: "Settings saved",
      lora_done: "Exported LoRA dataset. Samples",
      dream_done: "Sleep consolidated: ",
      dream_busy: "Nothing was consolidated: she is awake or dreaming at the moment.",
      letter_known: "This letter had arrived already, so it was not sent once more.",
      dream_unreadable: "Nothing was consolidated: the model's answer was not a readable dream.",
      approve: "Approve",
      approve_lookalike: "the letter goes to the server {server}, whose name can look like another one",
      approve_command: "The approval covers this command. The files that it starts can be changed later.",
      approve_holds_home: "This folder holds the home itself. Whoever can write there can change every switch.",
      reject: "Reject",
      cancel: "Cancel",
      check_now: "Check now",
      check_ok: "Checked",
      check_issue: "Check incomplete",
      check_down: "Service unavailable",
      check_web_disabled: "Web access is off",
      check_connectors_disabled: "Connectors are off",
      check_triage_disabled: "Email triage is off",
      check_disabled: "Inbox is not configured",
      check_configuration_changed: "This check was superseded",
      triage_on: "Enable this email monitor for",
      triage_off: "Disable this email monitor for",
      triage_route: "Default recipient for email alerts",
      triage_rule: "The oldest enabled monitor sets the recipient. Without one, alerts go to the primary resident.",
      trigger_briefing: "Morning Briefing",
      act_focus: "Active Focus Threads",
      act_approvals: "Pending Approvals",
      act_email_results: "Recent action results",
      act_tasks: "Background Subagent Tasks",
      act_monitors: "Sleep-Active Monitors",
      act_signals: "Recent Life Signals",
      signal_pending: "Pending", signal_delivered: "Delivered", signal_withdrawn: "Withdrawn",
      act_skills: "Saved Playbooks (room/skills)",
      act_peers: "Federated Peers & MCP",
      act_episodes: "Recent Wakings",
      act_habits: "Creator Rhythm & Habits",
      act_none: "Nothing here yet.",
      proactive_heading: "Sovereign Life Partner",
      opencode_go_key: "OpenCode Go API key",
      task_routing: "Track tasks from direct messages",
      task_routing_desc: "Recognise requests, follow-ups and standing instructions. An explicit command such as “cancel job 12” stops that job.",
      dream_hygiene: "Review ongoing projects during dreams",
      dream_hygiene_desc: "Space out automatic dreams, track projects and link corrected memories.",
      enable_life_partner: "Proactive Personal Life Partner mode",
      enable_life_partner_desc: "Automatic briefings, check-ins and habit profile. Tools, monitors, background tasks and mail alerts do not depend on it",
      enable_briefing: "Daily Morning Briefing",
      briefing_time: "Briefing Time (HH:MM)",
      enable_life_checkin: "Diary-based Life Check-ins",
      enable_connectors: "Enable Calendar, Email, GitHub Connectors & MCP Servers",
      enable_connectors_desc: "For mail this is only her own look into the inbox. Whether the home reads the mailbox is decided by the two switches below",
      enable_federation: "Enable Authenticated Tailscale Peer Federation",
      federation_hint: "The listener opens once a token is set, by default on 127.0.0.1:8427. Use the same token in both homes. For Tailscale, set the listen host to this device’s Tailscale IP. Any home with the token can write to this one. To shut a home out for good, set a new token.",
      starter_briefing: "Run Morning Briefing",
      starter_critique: "Stress-test my idea",
      starter_status: "Status & active threads",
      starter_mcp: "Connect a new resource",
      copy: "Copy",
      copied: "Copied",
      no_connection: "No connection to the home",
      model_away: "no answer since",
      rejected: "rejected",
      cmd_briefing: "Morning briefing now",
      cmd_model: "Switch the model, e.g. /model splash:auto",
      cmd_status: "State of the home and its residents",
      cmd_approve: "Requests that wait for your approval",
      cmd_monitors: "Active monitors",
      cmd_tasks: "Background tasks",
      cmd_skills: "Playbooks saved in room/skills",
      cmd_peers: "Connected homes",
      cmd_dream: "Consolidate memories now",
      action_failed: "Action failed",
      briefing_queued: "Briefing queued",
      next_wake: "next wake",
      quiet_waking: "(quiet waking)",
      in_progress: "(in progress)",
      steps: "steps",
      read: "Read",
      habit_samples: "Samples",
      habit_quiet: "Quiet",
      habit_style: "Style",
      style_concise: "concise",
      style_balanced: "balanced",
      style_detailed: "detailed",
      habit_routines: "Routines",
      habit_priorities: "Priorities",
      habit_preferences: "Preferences",
      habit_hypotheses: "Guesses",
      counterargument: "Counterargument",
      held_before: "Before that",
      changed_by: "Reason for the change",
      open_check: "Open check",
      superseded: "superseded",
      animal_mood: "Mood",
      animal_energy: "Energy",
      animal_hunger: "Hunger",
      animal_by: "via",
      animal_adopted: "adopted by",
      animal_bonds: "bonds",
      animal_events: "Recent activity",
      cu_requested: "Computer Use requested",
      cu_active: "Computer Use active until",
      cu_everybody: "all residents",
      minutes: "min",
      role_same: "(same as primary)",
      role_none: "(none)",
      role_cleared: "(cleared)",
      key_set: "API key set",
      key_needed: "needs API key in Settings",
      model_loaded: "loaded",
      model_context: "ctx",
      dream_episodes: "episodes",
      dream_insights: "insights",
      theme_switch: "Switch theme",
      menu: "Toggle sidebar",
      ui_language: "Interface language",
      switch_model: "Switch model",
      close: "Close",
    },
    uk: {
      model: "Модель",
      settings: "Налаштування",
      pause: "Пауза",
      resume: "Продовжити",
      residents: "Мешканці",
      actions: "Дії",
      wake_now: "Розбудити зараз",
      dream_now: "Осмислити сон",
      export_lora: "Експорт LoRA датасету",
      train_lora: "Навчити LoRA адаптер",
      nav_integrations_mcp: "Інтеграції та MCP",
      attach_image: "+ Фото",
      image_limit: "До листа можна додати до чотирьох зображень.",
      letter_first: "Спершу надішли або прибери свій лист.",
      letter_below: "Унизу новий лист.",
      new_letter: "Новий лист",
      older_letters: "Показати давніші листи",
      image_size: "Зображення може мати до 8 МБ, а всі зображення листа разом до 11 МБ.",
      name_taken: "«#» уже є. Вибери іншу назву або спершу прибери старий запис.",
      connections: "Підключення",
      choose_service: "Вибери сервіс",
      find_service: "Знайти сервіс, наприклад Gmail чи Claude",
      manage_connections: "Підключити сервіс або перевірити ключ",
      app_password: "Пароль застосунку",
      mail_login: "Логін, якщо відрізняється від адреси",
      email_password_missing: "Додай пароль застосунку в «Підключеннях»",
      email_problem_folder: "Не вдається відкрити папку з поштою: перевір шлях",
      email_problem_mbox: "У папці з поштою лежить файл, де всі листи разом (mbox). Потрібна папка, де кожен лист окремим файлом (Maildir)",
      email_problem_server: "Поштовий сервер недоступний: перевір сервер IMAP і мережу",
      email_problem_certificate: "Захищене з'єднання з поштовим сервером не вдається. Можливо, його сертифікат прострочений чи виданий на інше ім'я, порт неправильний або годинник цього комп'ютера відстає",
      email_problem_login: "Поштовий сервер не приймає адресу або пароль. Для Gmail потрібен пароль додатка",
      email_problem_inbox: "Поштовий сервер не показує вхідні листи",
      email_problem_letters: "Один із листів у скриньці не вдається прочитати",
      email_problem_other: "Остання перевірка пошти не вдалася. Причина є в журналі Anima",
      not_added: "Один запис заповнено, але не додано. Додай його або очисти поля.",
      slash_commands: "/ Команди",
      chatgpt_title: "Підписка ChatGPT або Codex",
      splash_url: "Адреса Splash",
      splash_key: "Ключ Splash",
      unsloth_url: "Адреса Unsloth",
      unsloth_key: "Ключ Unsloth",
      email_address: "Поштова адреса істоти",
      email_senders: "Твої адреси, з яких приймати листи (через кому)",
      email_imap: "Сервер IMAP (сервер:порт, якщо не 993)",
      email_smtp: "Сервер SMTP (сервер:порт, якщо не 587)",
      email_maildir: "Локальна папка Maildir (необов'язково)",
      github_token: "Токен GitHub (необов'язково)",
      github_hint: "Для сповіщень GitHub потребує класичного токена (ghp_…) з дозволом notifications.",
      typesafe_key: "Ключ TypeSafe Jev (API тваринок)",
      mcp_name: "Назва сервера",
      mcp_transport: "Спосіб підключення",
      mcp_stdio: "stdio (локальна команда / npx / python3)",
      mcp_command: "Команда",
      mcp_args: "Аргументи (через кому)",
      mcp_url: "Адреса сервера (URL)",
      mcp_private: "Дозволити localhost і приватні адреси Tailscale",
      mcp_env: "Дозволені змінні середовища (через кому, інші секрети не передаються)",
      mcp_allowed_beings: "Дозволені мешканці (ID через кому; порожньо = усі)",
      mcp_social: "Соціальний режим («чиста сумочка» — без домашніх інструментів і приватних листів)",
      mcp_social_badge: "соціальний · чиста сумочка",
      mcp_social_on: "Соціальний: УВІМК",
      mcp_social_off: "Соціальний: ВИМК",
      mcp_only_beings: "тільки: #",
      fed_instance: "Назва цієї домівки",
      fed_shared_token: "Спільний токен федерації",
      fed_host: "Адреса, на якій слухати (Tailscale IP)",
      fed_port: "Порт, на якому слухати",
      peers_connected: "Підключені піри",
      peer_name: "Назва нового піра",
      peer_url: "Адреса піра (URL)",
      peer_add: "Додати піра",
      mon_add: "Додати монітор",
      mon_name: "Назва монітора",
      mon_kind: "Вид",
      mon_http: "Сайт або адреса (чи працює)",
      mon_calendar: "Накладки в календарі та підготовка до зустрічей",
      mon_mail: "Рахунки та безпека в пошті",
      mon_system: "Місце на диску (на Linux і пам'ять)",
      mon_url: "Адреса (для сайту)",
      mon_changes: "Казати їй і про зміни тексту, наприклад ціни",
      mon_interval: "Інтервал (хвилини)",
      tag_enabled: "Увімкнено",
      tag_configured: "Налаштовано",
      tag_token: "Токен задано",
      tag_keyless: "Без токена, лише публічне",
      mcp_tools: "інструментів: #",
      mcp_sync: "Синхронізувати",
      mcp_no_value: "Дім не має значення для #: задай його в .env",
      enable: "Увімкнути",
      disable: "Вимкнути",
      remove: "Прибрати",
      removed: "Прибрано",
      added: "Додано",
      peer_ping: "Перевірити зв'язок",
      peer_online: "на зв'язку",
      mon_every: "що # хв",
      chatgpt_open: "Відкрити сторінку входу",
      mcp_connectors_off: "Конектори вимкнено, тож жодна істота не може користуватися цими серверами. Перемикач у розділі «Інтеграції».",
      tts_missing: "Chirp 3 HD: ключ GOOGLE_TTS_API_KEY ще не задано",
      tts_keys: "ключів",
      tts_left: "безкоштовних символів до кінця місяця",
      tts_voice: "голос",
      tts_speed: "швидкість",
      ph_optional: "необов'язково",
      ph_keep: "задай або лиши наявний",
      ph_pairs: "заповниться після першого повідомлення",
      fed_open: "Працює", fed_token: "Потрібен токен", fed_off: "Вимкнено", fed_closed: "Порт не відкрито",
      monitors_of: "Монітори істоти",
      image_read_error: "Не вдалося прочитати зображення. Прибери його або додай ще раз.",
      cu_allow: "Дозволити 30 хв",
      cu_revoke: "Забрати доступ",
      cu_deny: "Відхилити",
      cu_mode_label: "Computer Use (керування GUI)",
      cu_mode_ask: "Питати дозвіл — тимчасовий доступ",
      cu_mode_always: "Завжди дозволено — окремий Mac/VM",
      cu_mode_off: "Вимкнено — без доступу до GUI",
      embedding_model_label: "Модель семантичних ембедингів",
      embedding_model_hint: "Хмарна модель ембедингів отримує всі спогади, а з кожним пробудженням ще й твої нові листи та сповіщення, що чекають.",
      lora_base_label: "Базова модель LoRA (mlx-lm)",
      lora_auto_label: "Автоматично донавчати LoRA щомісяця",
      lora_hint: "Дім зберігає адаптер LoRA, але сам його не завантажує: запусти сервер із базовою моделлю та адаптером і вибери його як її модель.",
      self_feeds: "Підписки RSS",
      lora_train_started: "Навчання LoRA адаптера…",
      lora_train_done: "LoRA адаптер навчено: ",
      cu_granted_toast: "Доступ до Computer Use надано",
      cu_revoked_toast: "Доступ до Computer Use скасовано",
      cu_denied_toast: "Запит на Computer Use відхилено",
      tab_letters: "Листи",
      tab_activity: "Активність",
      tab_mind: "Розум і Я",
      tab_notes: "Нотатки",
      tab_positions: "Погляди і Пам'ять",
      tab_journal: "Щоденник",
      tab_animals: "Тваринки",
      tab_room: "Кімната",
      role_primary: "Основна (Чат)",
      role_background: "Фон і Сон",
      role_fallback: "Авто-резерв",
      background_hint: "Фонова модель працює в її власних пробудженнях і снах. Для цього вона читає твої останні листи й відповідає на них, якщо жодна з двох інших не може.",
      clear: "Прибрати",
      connect: "Підключити",
      disconnect: "Відключити",
      chatgpt_connected: "✓ Підключено",
      chatgpt_needed: "спершу підключи ChatGPT вище",
      chatgpt_plan_disabled: "⚠ Авторизовано, але дозвіл на використання плану ChatGPT не надано. Підключись ще раз.",
      chatgpt_revoke_unconfirmed: "⚠ Відключено локально, але віддалене відкликання не підтверджено. Перевір ChatGPT Settings → Usage (https://chatgpt.com/settings/usage).",
      chatgpt_waiting: "Очікую підтвердження у браузері…",
      chatgpt_idle: "Увійди через браузер. Якщо Аніма на іншому пристрої, після натискання кнопки відкрий посилання на вхід.",
      chatgpt_remote: "Входиш з іншого пристрою?",
      chatgpt_redirect_hint: "Якщо після входу браузер не відкриває 127.0.0.1, встав сюди повну адресу з рядка браузера. Нікому її не передавай.",
      chatgpt_finish: "Завершити вхід",
      no_animals: "Тваринок у домі ще немає. Лише сама істота вирішує, чи заводити тваринку і яку саме.",
      animals_engine_jev: "Jev API (ключ задано)",
      animals_engine_rule: "Локальні інстинкти (додай ключ TypeSafe Jev у Налаштуваннях, щоб увімкнути Jev API)",
      send: "Надіслати",
      composer_placeholder: "Напиши повідомлення… або / для команд",
      composer_hint: "Enter — надіслати · Shift+Enter — новий рядок · /model · /briefing",
      model_dialog_title: "Перемкнути мовну модель",
      model_dialog_desc: "Особистість, пам'ять і самоопис істоти лишаються незмінними при зміні моделі.",
      local_models: "Локальні моделі (Splash / Unsloth / Ollama / LM Studio)",
      cloud_presets: "Хмарні провайдери",
      refresh: "Оновити",
      custom_model_label: "Власна модель (provider:model@effort)",
      apply: "Застосувати",
      apply_all_beings: "Застосувати для всіх істот у домі",
      settings_title: "Налаштування та Підключення",
      settings_subtitle: "Автономність, моделі, інтеграції, MCP-сервери, піри Tailscale та монітори.",
      settings_local_note: "Ключі й паролі шифруються на цьому комп’ютері",
      snav_general: "Загальні та Партнер",
      snav_models: "Моделі та Голос",
      snav_integrations: "Інтеграції",
      snav_mcp: "MCP-сервери",
      snav_federation: "Федерація",
      snav_monitors: "Монітори",
      capabilities_heading: "Базові можливості та Тема",
      voice_memory_heading: "Голос, Розпізнавання та Пам'ять",
      int_calendar_title: "Календар і Зовнішні Конектори",
      int_email_title: "Власна Пошта та Тріаж",
      int_github_tg_title: "GitHub, Telegram і Тваринки",
      mcp_connected_title: "Підключені MCP-сервери",
      mcp_hint: "Істота також може сама запропонувати новий MCP через /approve",
      mcp_pages_hint: "Через сервер, який відкриває вебсторінки, кожен мешканець може прочитати цю сторінку з усіма листами, а через браузер і вирішувати на ній. Сервер, який може писати в папці, де лежить дім, може змінити будь-який перемикач.",
      mcp_add_title: "Додати MCP-сервер (stdio або HTTP)",
      mcp_connect_btn: "Додати і Синхронізувати",
      fed_heading: "Федерація між інстансами",
      theme_label: "Тема інтерфейсу",
      theme_auto: "Авто (Система)",
      theme_light: "Теплий алебастр (Світла)",
      theme_dark: "Глибокий обсидіан (Темна)",
      user_timezone_label: "Часовий пояс (IANA)",
      quiet_start_label: "Початок тихих годин (0–23)",
      quiet_end_label: "Кінець тихих годин (0–23)",
      cal_urls_label: "ICS-посилання календаря (по одному на рядок)",
      cal_paths_label: "Локальні .ics файли (по одному на рядок)",
      cal_cli_label: "Команда CLI календаря (необов'язково)",
      cal_cli_hint: "Для нагадувань команда має друкувати дані iCalendar (.ics). Інший текст можна лише прочитати.",
      email_senders_hint: "Листи з дозволених адрес вважаються твоїми, якщо поштовий сервіс не позначив їх як підроблені (dmarc=fail). Перед чимось незворотним вона перепитає.",
      enable_email_channel: "Пересилання листів творця",
      enable_email_triage: "Тріаж рахунків і безпеки",
      enable_web: "Веб-пошук і читання публічних сторінок",
      enable_server_mode: "Режим сервера (shell і тест-перевірений self-code)",
      cli_agents_label: "CLI-агенти для фонових задач (потрібен режим сервера; порожньо = вимкнено)",
      tts_mode_label: "Режим голосу в Telegram (Chirp 3 HD)",
      tts_mode_auto: "Авто — її вибір або відповідь на голос",
      tts_mode_always: "Завжди — голосове до кожної відповіді",
      tts_mode_off: "Вимкнено — тільки текст у Telegram",
      tts_rate_label: "Швидкість мовлення (0.25–2.0)",
      listen: "▶ Слухати",
      playing: "■ Стоп",
      tavily_key: "Ключ Tavily API",
      groq_key: "Ключ Groq API (Whisper v3 Turbo STT)",
      api_keys_heading: "Локальні сервери та API-ключі",
      telegram_heading: "Telegram-бот",
      tg_token: "Токен Telegram-бота",
      tg_chat: "ID чату в Telegram",
      tg_first: "Хто напише ботові першим, той вважатиметься тобою й отримає листи, що чекають. Тож напиши йому одразу після налаштування або введи ID свого чату.",
      tg_refused: "⚠ Telegram не віддає повідомлень цьому ботові. Якщо тут 401 або 404, токен неправильний",
      tg_stranger: "⚠ Ботові пишуть з іншого чату, ніж указано вище: {id}. Якщо бачиш там своє ім'я, введи сюди номер перед ним.",
      save: "Зберегти зміни",
      status_event_waiting: "очікує на подію",
      status_sleeping: "спить",
      status_awake: "не спить",
      status_dreaming: "снить",
      state_done: "завершено",
      state_running: "триває",
      state_failed: "не вдалося",
      state_interrupted: "перервано",
      state_queued: "у черзі",
      state_cancelled: "скасовано",
      state_pending: "чекає",
      state_approved: "схвалено",
      state_rejected: "відхилено",
      state_sending: "надсилається",
      state_executed: "виконано",
      state_delivery_unknown: "доставку не підтверджено",
      state_proposed: "запропоновано",
      state_accepted: "прийнято",
      state_declined: "відмовлено",
      status_paused: "на паузі",
      no_messages: "Листів ще немає. Напиши перше повідомлення, підкинь ідею на критичний розбір або запусти ранковий брифінг.",
      no_notes: "Особистих нотаток ще немає.",
      no_positions: "Записаних переконань ще немає.",
      no_memories: "Збережених спогадів ще немає.",
      no_episodes: "Пробуджень ще не було.",
      no_room_files: "У її кімнаті ще немає файлів.",
      older_files: "Старіших файлів, яких тут не показано",
      file_cut: "Файл довший. Показано його перші",
      pictures_lost: "Сторінка завантажилася наново, і цих зображень у листі вже немає. Додай їх ще раз:",
      older_entries: "Давніших записів, яких тут не показано",
      no_local_models: "Локальний сервер моделей не знайдено (запусти Splash, Unsloth Studio, Ollama або LM Studio і натисни Оновити).",
      creator: "Ти",
      system: "Дім",
      self_who: "Хто я",
      self_voice: "Голос і стиль",
      self_values: "Цінності",
      self_rules: "Власні правила",
      self_inclinations: "Вроджені схильності",
      self_threads: "Активні думки",
      self_anchors: "Якорі голосу",
      self_languages: "Мови",
      self_relationships: "Стосунки",
      positions_heading: "Сформовані позиції",
      mental_models_heading: "Живі ментальні моделі",
      memories_heading: "Незнищувана пам'ять",
      versions: "Попередні версії",
      whole_note: "Уся нотатка, знаків",
      inner_thought: "Внутрішня думка",
      tool_call: "Інструмент",
      connected: "Дім працює · на зв'язку",
      home_paused: "Дім на паузі: листи чекають, поки не натиснеш «Продовжити»",
      waking_now: "Думає…",
      model_switched: "Модель змінено на ",
      saved: "Налаштування збережено",
      lora_done: "Експортовано LoRA датасет. Прикладів",
      dream_done: "Сон осмислено: ",
      dream_busy: "Нічого не осмислено: вона зараз не спить або вже бачить сон.",
      letter_known: "Цей лист уже дійшов раніше, тож удруге його не надіслано.",
      dream_unreadable: "Нічого не осмислено: відповідь моделі не вдалося прочитати як сон.",
      approve: "Схвалити",
      approve_lookalike: "лист піде на сервер {server}, а його назва може бути схожа на іншу",
      approve_command: "Дозвіл стосується лише цієї команди. Файли, які вона запускає, можна змінити й потім.",
      approve_holds_home: "У цій папці лежить сам дім. Хто може в ній писати, може змінити будь-який перемикач.",
      reject: "Відхилити",
      cancel: "Скасувати",
      check_now: "Перевірити",
      check_ok: "Перевірено",
      check_issue: "Перевірку не завершено",
      check_down: "Сервіс недоступний",
      check_web_disabled: "Вебдоступ вимкнено",
      check_connectors_disabled: "Конектори вимкнено",
      check_triage_disabled: "Аналіз пошти вимкнено",
      check_disabled: "Поштову скриньку не налаштовано",
      check_configuration_changed: "Результат перевірки вже застарів",
      triage_on: "Увімкнути цей поштовий монітор для",
      triage_off: "Вимкнути цей поштовий монітор для",
      triage_route: "Основний одержувач поштових сповіщень",
      triage_rule: "Одержувача визначає найстаріший увімкнений монітор. Якщо таких немає, сповіщення отримує основний мешканець.",
      trigger_briefing: "Ранковий брифінг",
      act_focus: "Активні нитки уваги (Focus Threads)",
      act_approvals: "Черга підтверджень",
      act_email_results: "Останні результати дій",
      act_tasks: "Фонові задачі суб-агентів",
      act_monitors: "Фонові монітори (працюють уві сні)",
      act_signals: "Останні життєві сигнали",
      signal_pending: "У черзі", signal_delivered: "Доставлено", signal_withdrawn: "Відкликано",
      act_skills: "Збережені скіли (room/skills)",
      act_peers: "Федерація та MCP",
      act_episodes: "Останні пробудження",
      act_habits: "Ритм і звички творця",
      act_none: "Поки що порожньо.",
      proactive_heading: "Суверенний особистий партнер",
      opencode_go_key: "API-ключ OpenCode Go",
      task_routing: "Відстежувати завдання з прямих повідомлень",
      task_routing_desc: "Розпізнавати прохання, уточнення й постійні вказівки. Явна команда «скасуй запуск 12» зупинить цей запуск.",
      dream_hygiene: "Переглядати поточні проєкти під час снів",
      dream_hygiene_desc: "Робити паузи між автоматичними снами, відстежувати проєкти й пов’язувати уточнені спогади.",
      enable_life_partner: "Режим проактивного особистого партнера",
      enable_life_partner_desc: "Автоматичні брифінги, check-in і профіль звичок. Інструменти, монітори, фонові задачі й поштові сповіщення від нього не залежать",
      enable_briefing: "Щоденний ранковий брифінг",
      briefing_time: "Час брифінгу (HH:MM)",
      enable_life_checkin: "М'які життєві check-in за щоденником",
      enable_connectors: "Увімкнути конектори Календаря, Пошти, GitHub і MCP-сервери",
      enable_connectors_desc: "Для пошти це лише її власний погляд у скриньку. Чи читає скриньку дім, вирішують два перемикачі нижче",
      enable_federation: "Увімкнути захищену федерацію по Tailscale",
      federation_hint: "Порт відкривається, щойно задано токен, типово 127.0.0.1:8427. В обох домівках потрібен однаковий токен. Для Tailscale вкажи як адресу IP цього пристрою в мережі Tailscale. Писати сюди може кожна домівка з цим токеном. Щоб закрити доступ якійсь із них назавжди, задай новий токен.",
      starter_briefing: "Запустити ранковий брифінг",
      starter_critique: "Розбери мою ідею критично",
      starter_status: "Статус і активні думки",
      starter_mcp: "Підключити новий ресурс / MCP",
      copy: "Копіювати",
      copied: "Скопійовано",
      no_connection: "Немає зв'язку з домом",
      model_away: "без відповіді з",
      rejected: "відхилено",
      cmd_briefing: "Ранковий брифінг зараз",
      cmd_model: "Змінити модель, наприклад /model splash:auto",
      cmd_status: "Стан дому й мешканців",
      cmd_approve: "Запити, що чекають на твій дозвіл",
      cmd_monitors: "Увімкнені монітори",
      cmd_tasks: "Фонові задачі",
      cmd_skills: "Скіли, збережені в room/skills",
      cmd_peers: "Підключені домівки",
      cmd_dream: "Осмислити спогади зараз",
      action_failed: "Не вдалося виконати",
      briefing_queued: "Брифінг у черзі",
      next_wake: "наступне пробудження",
      quiet_waking: "(тихе пробудження)",
      in_progress: "(ще триває)",
      steps: "кроків",
      read: "Прочитати",
      habit_samples: "Спостережень",
      habit_quiet: "Тихі години",
      habit_style: "Стиль",
      style_concise: "стислий",
      style_balanced: "помірний",
      style_detailed: "докладний",
      habit_routines: "Розпорядок",
      habit_priorities: "Пріоритети",
      habit_preferences: "Уподобання",
      habit_hypotheses: "Здогади",
      counterargument: "Контраргумент",
      held_before: "Раніше",
      changed_by: "Причина зміни",
      open_check: "Ще перевірити",
      superseded: "замінено",
      animal_mood: "Настрій",
      animal_energy: "Енергія",
      animal_hunger: "Голод",
      animal_by: "через",
      animal_adopted: "опікується",
      animal_bonds: "прив'язаність",
      animal_events: "Останні події",
      cu_requested: "Запит на Computer Use",
      cu_active: "Computer Use активний до",
      cu_everybody: "усі мешканці",
      minutes: "хв",
      role_same: "(як основна)",
      role_none: "(немає)",
      role_cleared: "(прибрано)",
      key_set: "ключ API задано",
      key_needed: "потрібен ключ API в налаштуваннях",
      model_loaded: "завантажено",
      model_context: "контекст",
      dream_episodes: "епізодів",
      dream_insights: "висновків",
      theme_switch: "Змінити тему",
      menu: "Бічна панель",
      ui_language: "Мова інтерфейсу",
      switch_model: "Змінити модель",
      close: "Закрити",
    },
  };

  const SLASH_COMMANDS = ["/briefing", "/model ", "/status", "/approve", "/monitors", "/tasks", "/skills", "/peers", "/dream"];

  const MCP_PRESETS = {
    github: { name: "github", transport: "stdio", command: "npx", args: "-y, @modelcontextprotocol/server-github", env_keys: "GITHUB_PERSONAL_ACCESS_TOKEN", url: "", allow_private: false },
    fetch: { name: "fetch", transport: "stdio", command: "uvx", args: "mcp-server-fetch", env_keys: "", url: "", allow_private: false },
    filesystem: { name: "workspace", transport: "stdio", command: "npx", args: "-y, @modelcontextprotocol/server-filesystem, /tmp", env_keys: "", url: "", allow_private: false },
    http: { name: "custom-http", transport: "http", command: "", args: "", env_keys: "", url: "http://127.0.0.1:8080/mcp", allow_private: true },
  };

  // A browser can refuse these two (one that blocks all cookies does), have none, or have no room. What it does not take lasts as long as the page.
  const [localStorage, sessionStorage] = ["localStorage", "sessionStorage"].map((name) => {
    const kept = new Map();
    const ask = (what) => { try { return what(window[name]); } catch (_) { return null; } };
    return {
      getItem: (key) => kept.get(key) ?? ask((store) => store.getItem(key)),
      setItem: (key, text) => { if (ask((store) => { store.setItem(key, text); return true; })) kept.delete(key); else kept.set(key, String(text)); },
      removeItem: (key) => { kept.delete(key); ask((store) => store.removeItem(key)); },
    };
  });

  let lang = localStorage.getItem("anima_ui_lang") || "en";
  let themePref = localStorage.getItem("anima_ui_theme") || "auto";
  let homeState = null;
  // Only commit the visible recipient together with the corresponding data.
  let activeBeingId = sessionStorage.getItem("anima_shown") || "primary";  // a phone loads a page anew that was not in front, see keptDraft()
  let requestedBeingId = activeBeingId;
  let stateVersion = 0;  // of the newest question for the state of the home
  let stateShown = 0;  // of the one whose answer is shown
  let loads = 0;
  let viewVersion = 0;
  const drafts = new Map();
  // Also in the browser: a phone throws away a page that is not in front, and loads it again later.
  function keepDraft(id, text) {
    sessionStorage.setItem(`anima_draft_${id}`, text);
  }
  const keptDraft = (id) => sessionStorage.getItem(`anima_draft_${id}`) || "";
  // Pictures are too large for that, but he has to know that they are gone.
  function keepNames(id, images) {
    sessionStorage.setItem(`anima_draft_pictures_${id}`, images.map((img) => img.name).join(", "));
  }
  // Behind which letter he has pressed "Send", as long as the home has not answered.
  function keepSending(id, after, request = null) {
    if (request) unanswered.set(id, request);
    const key = `anima_draft_request_${id}`;
    sessionStorage.removeItem(key);
    if (after === null) sessionStorage.removeItem(`anima_draft_sent_${id}`);
    else {
      sessionStorage.setItem(`anima_draft_sent_${id}`, after);
      // Attachments cannot be restored after a reload. Never save their bytes here.
      if (request) sessionStorage.setItem(key, JSON.stringify(pendingImages.length ? { id: request.id } : request));
    }
  }
  // With a photo more or less it is another letter, or again the one whose answer got lost.
  function keepPhotos() {
    const first = unanswered.get(activeBeingId);
    const same = first && first.letter === JSON.stringify([$("chat-input").value.trim(), pendingImages.map((im) => ({ mime_type: im.mime_type, data_b64: im.data_b64 }))]);
    keepNames(activeBeingId, pendingImages);
    keepSending(activeBeingId, same ? first.after : null, same ? first : null);
  }
  // Or nothing if she has it already: the page was thrown away after "Send", before the home could answer.
  function unsentDraft(id, letters) {
    const names = sessionStorage.getItem(`anima_draft_pictures_${id}`);
    const after = sessionStorage.getItem(`anima_draft_sent_${id}`);
    let request;
    if (after !== null) {
      try { request = JSON.parse(sessionStorage.getItem(`anima_draft_request_${id}`)); } catch (_) {}
    }
    const last = letters?.filter((m) => m.sender_type === "creator").at(-1);
    // Older drafts had no request ID. For new ones another device may
    // have sent the same words, or a newer letter may have arrived.
    // A null ID is a different client without a receipt. Only old
    // servers omit the field from every message.
    const legacy = !request?.id || (last && (!last.channel || last.channel === "web") &&
      !letters.some((m) => "web_sent_id" in m));
    const sent = legacy
      ? after !== null && last?.id > Number(after) && (keptDraft(id).trim() || "[Image attached]") === last.content
      : letters?.some((m) => m.web_sent_id === request.id);
    const lost = !sent && names;
    keepNames(id, []);
    if (!sent && !lost && request?.id && request.letter === JSON.stringify([keptDraft(id).trim(), []])) unanswered.set(id, request);
    else {
      unanswered.delete(id);
      keepSending(id, null);
    }
    if (sent) keepDraft(id, "");
    if (lost) showToast(`${t("pictures_lost")} ${lost}`);
    return keptDraft(id);
  }
  const sending = new Set();
  const working = new Set();  // buttons at work, each with its resident
  const unanswered = new Map();  // the last letter to each resident, as long as the home has not answered
  let overview = null;
  let activityData = null;
  let activeTab = "letters";
  let activeModelRole = "primary";
  let modelTarget = null;
  let catalogVersion = 0;
  let activeSettingsSection = "general";
  let commandReplies = [];
  let pendingImages = [];

  const $ = (id) => document.getElementById(id);
  const t = (key) => (I18N[lang] && I18N[lang][key]) || I18N.en[key] || key;

  // On the screen a colour shows what is chosen, and a screen reader needs to be told.
  function choose(node, on) {
    node.classList.toggle("active", on);
    node.setAttribute(node.getAttribute("role") === "tab" ? "aria-selected" : "aria-pressed", String(on));
  }

  const stateWord = (state) => (I18N.en["state_" + state] ? t("state_" + state) : state);

  // An emoji takes two places in a string.
  const initialOf = (name) => ([...String(name || "").trim()][0] || "A").toUpperCase();

  // On the clock of the one who reads it. The home stores UTC.
  function localTime(stamp) {
    const time = new Date(stamp || "");
    return Number.isNaN(time.getTime()) ? "" : time.toLocaleString("sv").slice(0, 16);
  }

  function el(tag, attrs = {}, ...children) {
    const node = document.createElement(tag);
    for (const [k, v] of Object.entries(attrs)) {
      if (k === "class") node.className = v;
      else if (k === "text") node.textContent = v;
      else if (k.startsWith("on") && typeof v === "function") node.addEventListener(k.slice(2), v);
      else if (v !== null && v !== undefined) node.setAttribute(k, String(v));
    }
    for (const ch of children) {
      if (ch === null || ch === undefined) continue;
      node.appendChild(typeof ch === "string" ? document.createTextNode(ch) : ch);
    }
    return node;
  }

  function applyTheme(pref) {
    themePref = ["auto", "light", "dark"].includes(pref) ? pref : "auto";
    localStorage.setItem("anima_ui_theme", themePref);
    if (themePref === "auto") {
      document.documentElement.removeAttribute("data-theme");
    } else {
      document.documentElement.setAttribute("data-theme", themePref);
    }
    const btn = $("btn-theme");
    if (btn) {
      btn.textContent = themePref === "dark" ? "☾" : (themePref === "light" ? "☀" : "◐");
      btn.title = `${t("theme_switch")}: ${t("theme_" + themePref)}`;
    }
    if ($("set-theme-select")) $("set-theme-select").value = themePref;
  }

  let toastTimer = null;
  const inFront = () => [...document.querySelectorAll("dialog[open]")].pop() || document.body;  // a dialog covers everything else
  function showToast(msg) {
    const node = $("toast");
    inFront().append(node);
    node.textContent = String(msg || "");
    node.hidden = false;
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => { node.hidden = true; }, Math.max(3600, 70 * node.textContent.length));  // as long as it takes to read it
  }

  let silence = new AbortController();  // ends what waits for a home that is silent, see connectEvents()
  let answered = 0;
  async function api(path, opts = {}) {
    const res = await fetch(path, {
      headers: { "Content-Type": "application/json" },
      signal: silence.signal,
      ...opts,
    }).catch(() => { throw new Error(t("no_connection")); });
    answered = Date.now();
    const data = await res.json().catch(() => {  // A proxy can answer with a page of its own.
      throw Object.assign(new Error(`${t("no_connection")} (HTTP ${res.status})`), { status: res.status });
    });
    // A terminal decision consumed the command. Keep its result in Letters
    // and refresh pending approvals even when SMTP could not confirm delivery.
    const decided = path === "/api/message" && data.command === "/approve" && data.reply
      && ["failed", "delivery_unknown"].includes(data.status);
    if (!res.ok && !decided) throw Object.assign(new Error(data.error || data.reply || `HTTP ${res.status}`), { status: res.status });
    return data;
  }

  async function copyText(text) {
    if (navigator.clipboard) return navigator.clipboard.writeText(text);
    // Browsers offer it only to https and to this computer.
    const focused = document.activeElement;
    const box = el("textarea", { class: "copy-box", readonly: "" });
    box.value = text;
    document.body.append(box);
    box.select();
    box.setSelectionRange(0, text.length);  // for iPhones
    const done = document.execCommand("copy");
    box.remove();
    focused?.focus({ preventScroll: true });
    if (!done) throw new Error();
  }

  /* ---- Safe DOM-only Markdown renderer (pure DOM nodes) ---- */
  function appendInlineMarkdown(parent, text) {
    // Asterisks before a space, a slash or an ending such as .py are multiplication or file patterns, not emphasis.
    const tokenRe = /(`[^`]+`|\*\*(?!\s)[^*]*[^*\s]\*\*|\*(?!\s|\.\w|[/\\])[^*\n]*[^*\s]\*|\[([^\]]+)\]\((https?:\/\/(?:[^\s()]|\([^\s()]*\))+)\)|<https?:\/\/[^\s<>]+>|https?:\/\/[^\s<>\u3000-\u3002\u3008-\u3011\uff01\uff08\uff09\uff0c\uff1b\uff1f]+)/g;  // nobody puts a blank behind a Chinese or Japanese full stop
    const inWord = (ch) => /[\p{L}\p{N}]/u.test(ch || "");
    const isSlash = (ch) => ch === "/" || ch === "\\";
    let last = 0;
    let m;
    while ((m = tokenRe.exec(text)) !== null) {
      if (m.index > last) parent.appendChild(document.createTextNode(text.slice(last, m.index)));
      const tok = m[0];
      const next = text[m.index + tok.length];
      if (tok.startsWith("`")) {
        parent.appendChild(el("code", { class: "md-inline-code", text: tok.slice(1, -1) }));
      } else if (tok.startsWith("*") && (inWord(text[m.index - 1])
        || (!tok.startsWith("**") && "/\\".includes(text[m.index - 1] || " ") && text[m.index - 2] !== "*")
        || (tok.startsWith("**") ? /[([{]\*\*$/.test(tok) || (isSlash(tok[2]) && (isSlash(tok.at(-3)) || isSlash(next))) : inWord(next)))) {
        parent.appendChild(document.createTextNode(tok));  // 2*3*4, 10**-3, logs/*old, **/build/**
      } else if (tok.startsWith("**")) {
        appendInlineMarkdown(parent.appendChild(el("strong")), tok.slice(2, -2));  // it can hold a link
      } else if (tok.startsWith("*")) {
        appendInlineMarkdown(parent.appendChild(el("em")), tok.slice(1, -1));
      } else if (tok.startsWith("<")) {
        parent.appendChild(el("a", { href: tok.slice(1, -1), target: "_blank", rel: "noopener noreferrer", text: tok.slice(1, -1) }));
      } else if (tok.startsWith("[")) {
        const a = el("a", { href: m[3], target: "_blank", rel: "noopener noreferrer", text: m[2] });
        parent.appendChild(a);
      } else if (tok.startsWith("http://") || tok.startsWith("https://")) {
        const signs = /[.,;:!?"'»›”“’‘…|~。、，．；：！？]+$/;
        let cleanUrl = tok.replace(signs, "");
        const open = () => ({ ")": "(", "]": "[", "}": "{", "）": "（", "】": "【", "」": "「", "』": "『", "》": "《" })[cleanUrl.slice(-1)];  // of the bracket at the end
        while (open() && cleanUrl.split(cleanUrl.slice(-1)).length > cleanUrl.split(open()).length) cleanUrl = cleanUrl.slice(0, -1).replace(signs, "");
        const trailing = tok.slice(cleanUrl.length);
        parent.appendChild(el("a", { href: cleanUrl, target: "_blank", rel: "noopener noreferrer", text: cleanUrl }));
        if (trailing) parent.appendChild(document.createTextNode(trailing));
      }
      last = m.index + tok.length;
    }
    if (last < text.length) parent.appendChild(document.createTextNode(text.slice(last)));
  }

  function renderMarkdown(rawText) {
    const root = el("div", { class: "md-body" });
    const src = String(rawText || "");
    // A title only where the fence begins its line. A block with code in it has a longer fence than that code.
    const fenceRe = /(?:^[ \t]*(?=`{3,}[^\n`]*\n)|(?=`{3,}[\w-]*\n))(`{3,})([^\n`]*)\n([\s\S]*?)\1/gm;
    const segments = [];
    let pos = 0;
    let fm;
    while ((fm = fenceRe.exec(src)) !== null) {
      if (fm.index > pos) segments.push({ type: "text", content: src.slice(pos, fm.index) });
      // In a list the whole block is indented like its fence, which can stand right behind the number. That is no part of the code, as far as every line has it.
      const code = fm[3].replace(/\n[ \t]*$/, "").split("\n");
      let indent = src.slice(src.lastIndexOf("\n", fm.index - 1) + 1, fm.index + fm[0].indexOf("`")).replace(/\S/g, " ");
      while (code.some((ln) => ln.trim() && !ln.startsWith(indent))) indent = indent.slice(0, -1);
      segments.push({ type: "code", lang: fm[2].trim().split(/\s/)[0] || "text", content: code.map((ln) => ln.slice(indent.length)).join("\n") });
      pos = fm.index + fm[0].length;
    }
    if (pos < src.length) segments.push({ type: "text", content: src.slice(pos) });

    let indents = [];  // of the points above the present one, also if there is code between them
    for (const seg of segments) {
      if (seg.type === "code") {
        const copyBtn = el("button", {
          type: "button",
          class: "btn small ghost",
          text: t("copy"),
          onclick: async () => {
            try {
              await copyText(seg.content);
              copyBtn.textContent = t("copied");
              setTimeout(() => { copyBtn.textContent = t("copy"); }, 1500);
            } catch (_) {
              showToast(t("action_failed"));
            }
          },
        });
        root.appendChild(
          el(
            "div",
            { class: "md-code-wrap" },
            el("div", { class: "md-code-head" }, el("span", { text: seg.lang }), copyBtn),
            el("pre", { class: "md-code-pre", text: seg.content }),
          ),
        );
        continue;
      }

      const lines = seg.content.split("\n");
      let para = [];
      let listEl = null;
      let listTag = "";
      let lastNumber;

      const flushPara = () => {
        if (!para.length) return;
        const p = el("p");
        appendInlineMarkdown(p, para.join("\n"));
        root.appendChild(p);
        para = [];
      };
      const flushList = () => {
        if (listEl) {
          root.appendChild(listEl);
          listEl = null;
          listTag = "";
        }
        lastNumber = undefined;
      };

      for (const ln of lines) {
        if (/^(?![-*•]\s|\d+\.\s)\S/.test(ln)) indents = [];  // an indented text still belongs to its point
        const trim = ln.trim();
        if (!trim) {
          flushPara();
          flushList();
          continue;
        }
        const hMatch = trim.match(/^(#{1,3})\s+(.+)$/);
        if (hMatch) {
          flushPara();
          flushList();
          const tag = hMatch[1].length === 1 ? "h2" : (hMatch[1].length === 2 ? "h3" : "h4");
          const h = el(tag);
          appendInlineMarkdown(h, hMatch[2]);
          root.appendChild(h);
          continue;
        }
        if (trim.startsWith("> ")) {
          flushPara();
          flushList();
          const bq = el("blockquote");
          appendInlineMarkdown(bq, trim.slice(2));
          root.appendChild(bq);
          continue;
        }
        const ulMatch = trim.match(/^[-*•]\s+(.+)$/);
        const olMatch = trim.match(/^(\d+)\.\s+(.+)$/);
        if (ulMatch || olMatch) {
          flushPara();
          const wanted = ulMatch ? "ul" : "ol";
          if (!listEl || listTag !== wanted) {
            flushList();
            listEl = el(wanted);
            listTag = wanted;
          }
          // The numbers of the author, except in a list that is written as 1. 1. 1. at one indentation
          const number = olMatch && ln.search(/\S/) + ":" + olMatch[1];
          const li = el("li", olMatch && number !== lastNumber ? { value: olMatch[1] } : {});
          lastNumber = number;
          const indent = ln.match(/^\s*/)[0].replace(/\t/g, "    ").length;
          indents = [...indents.filter((one) => one < indent), indent];
          if (indents.length > 1) li.style.marginLeft = `${1.5 * Math.min(indents.length - 1, 5)}em`;  // a phone has no room for more
          appendInlineMarkdown(li, ulMatch ? ulMatch[1] : olMatch[2]);
          listEl.appendChild(li);
          continue;
        }
        flushList();
        para.push(ln);
      }
      flushPara();
      flushList();
    }
    return root;
  }

  function applyI18n() {
    document.documentElement.lang = lang;
    document.querySelectorAll("[data-i18n]").forEach((node) => {
      const k = node.getAttribute("data-i18n");
      if (k) node.textContent = t(k);
    });
    document.querySelectorAll("[data-i18n-placeholder]").forEach((node) => { node.placeholder = t(node.dataset.i18nPlaceholder); });
    if ($("chat-input")) $("chat-input").placeholder = t("composer_placeholder");
    document.querySelectorAll("[data-i18n-label]").forEach((node) => {
      for (const name of ["aria-label", "title"]) if (node.hasAttribute(name)) node.setAttribute(name, t(node.dataset.i18nLabel));
    });
    applyTheme(localStorage.getItem("anima_ui_theme") || "auto");  // he may have chosen another one in another tab
    document.querySelectorAll(".lang-btn").forEach((btn) => {
      choose(btn, btn.dataset.lang === lang);
    });
    if ($("live-status").textContent) showLive();
    if (homeState && $("btn-pause")) {
      $("btn-pause").textContent = homeState.paused ? t("resume") : t("pause");
    }
    if (overview) renderAll();
  }

  function greetingForHour() {
    const h = new Date().getHours();
    if (lang === "uk") {
      if (h < 6) return "Тихої ночі";
      if (h < 12) return "Доброго ранку";
      if (h < 18) return "Доброго дня";
      return "Доброго вечора";
    }
    if (h < 6) return "Quiet night";
    if (h < 12) return "Good morning";
    if (h < 18) return "Good afternoon";
    return "Good evening";
  }

  // Nothing in a closed side bar can have the focus. With the keyboard he goes on at the button that has opened it.
  function closeSidebar() {
    const bar = $("sidebar");
    if (bar.classList.contains("open") && bar.contains(document.activeElement)) $("btn-toggle-sidebar").focus({ preventScroll: true });
    bar.classList.remove("open");
  }

  function renderBeings() {
    const list = $("beings-list");
    list.replaceChildren();
    for (const b of (homeState?.beings || [])) {
      const st = b.display_status || b.status || "sleeping";
      const initial = initialOf(b.name);
      const item = el(
        "li",
        { "data-key": b.id },
        el(
          "button",
          {
            type: "button",
            class: "being-item" + (b.id === activeBeingId ? " active" : ""),
            ...(b.id === activeBeingId && { "aria-current": "true" }),
            onclick: () => {
              closeSidebar();
              loadBeing(b.id).catch((err) => showToast(err.message));
            },
          },
          el("div", { class: "resident-orb " + st, text: initial }),
          el(
            "div",
            { class: "being-item-body" },
            el(
              "div",
              { class: "being-item-top" },
              el("span", { class: "being-item-name", text: b.name || b.id }),
              el("span", { class: "status-pill " + st, text: t("status_" + st) || st }),
            ),
            el("span", { class: "being-item-sub" }, isUnread(b) ? el("strong", { class: "unread", text: `${t("new_letter")} · ` }) : null, b.model || ""),
          ),
        ),
      );
      list.appendChild(item);
    }
  }

  const residentName = (id) => {
    const beings = homeState?.beings || [];
    const name = beings.find((one) => one.id === id)?.name || id;
    return beings.some((one) => one.id !== id && one.name.toLowerCase() === name.toLowerCase()) ? `${name} (${id})` : name;
  };

  // The newest letter of each resident that this browser has shown. The others are marked until he opens them.
  const seenLetters = () => JSON.parse(localStorage.getItem("anima_seen_letters") || "null");
  const markSeen = (beings) => localStorage.setItem("anima_seen_letters",
    JSON.stringify({ ...seenLetters(), ...Object.fromEntries(beings.map((b) => [b.id, b.newest_letter])) }));
  const isUnread = (b) => Boolean(b.newest_letter) && b.newest_letter !== seenLetters()?.[b.id];

  let accessEnds = null;
  async function allowComputer(ev) {
    const request = JSON.parse(ev.currentTarget.dataset.request);
    await runButtonAction(ev, async () => {
      try {
        await api("/api/computer/allow", { method: "POST", body: JSON.stringify({ minutes: request.minutes, request }) });
        showToast(`${residentName(request.being_id)}: ${t("cu_granted_toast")} (${request.minutes} ${t("minutes")})`);
      } finally {
        await loadState();
      }
    });
  }

  // It denies the request beside it. The button beside the running access has none, and ends the access of everybody.
  async function endComputer(ev) {
    const request = JSON.parse(ev.currentTarget.dataset.request || "null");
    await runButtonAction(ev, async () => {
      try {
        await api("/api/computer/revoke", { method: "POST", body: JSON.stringify(request ? { request } : {}) });
        showToast(request ? `${residentName(request.being_id)}: ${t("cu_denied_toast")}` : t("cu_revoked_toast"));
      } finally {
        await loadState();
      }
    });
  }

  // A new request stands below those that he sees, or its button would come under the mouse that is on another one.
  function showBanner(banner) {
    if (banner.hidden) document.querySelector(".nav-strip").before(banner);
    banner.hidden = false;
  }

  // If one goes while his mouse is on its button, the next line comes up under it. A click at once was meant for the one that has gone.
  function hideBanner(banner) {
    const aimed = banner.querySelector("button:hover");
    if (!banner.hidden && aimed) jumped = { aim: banner.id, spot: aimed.getBoundingClientRect(), at: Date.now() };
    banner.hidden = true;
  }

  function renderComputerUseBanner() {
    clearTimeout(accessEnds);
    const cu = homeState?.computer_use || overview?.computer_use || {};
    // Who has the computer stands above, so that a request which comes in does not push the button away that ends it.
    const running = cu.mode === "ask" && cu.active;
    $("cu-active").hidden = !running;
    if (running) {
      const ends = Object.entries(cu.grants).sort(([, one], [, other]) => Date.parse(one) - Date.parse(other));
      $("cu-active-text").replaceChildren(...ends.map(([id, until], n) =>  // only once in words, or a phone has no room for two residents
        el("div", { text: `${n ? "" : `🖥️ ${t("cu_active")} `}${localTime(until)} · ${id ? residentName(id) : t("cu_everybody")}` })));
      const left = Date.parse(ends[0][1]) - Date.now();
      accessEnds = setTimeout(() => loadState().catch(() => {}), Math.min(2 ** 31 - 1, Math.max(0, left) + 1500));  // nothing else tells when it is over
    }
    const asked = cu.mode !== "off" && cu.pending;
    if (!asked) return hideBanner($("cu-banner"));
    const mins = asked.minutes || 30;
    $("cu-banner-text").textContent = `🖥️ ${residentName(asked.being_id)}: ${t("cu_requested")} (${mins} ${t("minutes")}): "${asked.reason}"`;
    // As with approvals: another request must not take over a button that has the focus or is being pressed.
    const request = JSON.stringify({ being_id: asked.being_id, reason: asked.reason, minutes: mins });
    if ($("btn-cu-allow").dataset.request !== request) {
      for (const [id, answer] of [["btn-cu-allow", allowComputer], ["btn-cu-deny", endComputer]]) {
        const next = $(id).cloneNode(true);
        next.disabled = false;
        next.dataset.request = request;
        next.addEventListener("click", answer);
        $(id).replaceWith(next);
      }
    }
    $("btn-cu-allow").textContent = lang === "uk" ? `Дозволити ${mins} хв` : `Allow ${mins}m`;
    showBanner($("cu-banner"));
  }

  // A button with a cross says in words what it removes: to a screen reader, and under the mouse.
  const removes = (name) => ({ text: "×", "aria-label": `${t("remove")}: ${name}`, title: `${t("remove")}: ${name}` });

  function renderAttachPreview() {
    const box = $("attach-preview");
    box.replaceChildren();
    if (!pendingImages.length) {
      box.hidden = true;
      return;
    }
    box.hidden = false;
    pendingImages.forEach((img, idx) => {
      box.appendChild(
        el(
          "span",
          { class: "attach-chip" },
          el("span", { text: (img.failed ? "⚠️ " : img.data_b64 ? "🖼️ " : "… ") + img.name }),
          el("button", {
            type: "button",
            ...removes(img.name),
            onclick: () => {
              if (slipped || sending.has(activeBeingId)) return;
              pendingImages.splice(idx, 1);
              keepPhotos();
              renderAttachPreview();
              updateResidentControls();
            },
          }),
        ),
      );
    });
  }

  function renderHeader() {
    const b = overview?.being || (homeState?.beings || []).find((x) => x.id === activeBeingId);
    if (!b) return;
    const name = b.name || activeBeingId || "Anima";
    const kind = b.kind === "primary" ? "primary · " : "";  // of the others it is only what somebody has wished for, see Mind & Self
    const status = b.display_status || b.status || "sleeping";
    const statusLabel = t("status_" + status) || status;
    $("being-name").textContent = name;
    if ($("being-avatar")) $("being-avatar").textContent = initialOf(name);
    const away = overview?.model_away ? `⚠ ${t("model_away")} ${localTime(overview.model_away_since)}`.trim() : "";
    $("open-model-modal").classList.toggle("away", Boolean(away));
    $("active-model-label").textContent = `${away && `${away}\n`}${b.model || homeState?.default_model || "—"}`;
    $("active-model-label").title = overview?.model_away || "";
    const mood = b.state?.mood ? ` · ${b.state.mood}` : "";
    const next = homeState?.paused ? ` · ${t("status_paused")}` : b.next_wake_at ? ` · ${t("next_wake")} ${localTime(b.next_wake_at)}` : "";
    $("being-meta").textContent = `${kind}${statusLabel}${mood}${next}`;
    $("home-pulse").classList.toggle("paused", Boolean(homeState?.paused));
    $("btn-pause").textContent = homeState?.paused ? t("resume") : t("pause");

    const pendCount = activityData?.being_id === activeBeingId ? (activityData.pending_approvals || []).length : 0;
    const badge = $("activity-badge");
    if (badge) {
      badge.hidden = pendCount === 0;
      badge.textContent = String(pendCount);
    }
    renderComputerUseBanner();
  }

  let activeAudio = null;

  function sendQuickPrompt(text) {
    const input = $("chat-input");
    if (!input) return;
    if (input.value.trim()) return showToast(t("letter_first"));
    input.value = text;
    autoSizeTextarea(input);
    input.focus();
    if (text.startsWith("/")) {
      $("chat-form").requestSubmit();
    }
  }

  // The newest letter stays in view until somebody scrolls up to read.
  let followLetters = true;
  let feedTop = 0;
  function toNewestLetter() {
    followLetters = true;
    const feed = $("chat-feed");
    if (!feed.querySelector(".chat-empty")) feed.scrollTop = feed.scrollHeight;
    feedTop = feed.scrollTop;  // a list that was drawn anew can be shorter, and that is no scrolling up
  }
  const keepNewestLetter = () => { if (followLetters) toNewestLetter(); };
  $("chat-feed").addEventListener("scroll", () => {
    const feed = $("chat-feed");
    if (!feed.clientHeight) return;
    if (feed.scrollHeight - feed.scrollTop - feed.clientHeight < 40) followLetters = true;
    else if (feed.scrollTop < feedTop) followLetters = false;  // else only the letters below have grown, by a picture
    feedTop = feed.scrollTop;
  });
  $("chat-feed").addEventListener("load", (ev) => {  // a picture needs room
    const [feed, row] = [$("chat-feed"), ev.target.closest(".msg-row")];
    const grown = row.offsetHeight - (row.dataset.height ?? row.offsetHeight);
    row.dataset.height = row.offsetHeight;
    // Safari does not keep the place of a reader when something above him grows.
    const above = ev.target.getBoundingClientRect().top < feed.getBoundingClientRect().top;
    if (above && !followLetters && getComputedStyle(feed).overflowAnchor !== "auto") feed.scrollTop += grown;
    keepNewestLetter();
  }, true);
  new ResizeObserver(keepNewestLetter).observe($("chat-feed"));  // another tab, a banner, a longer draft

  // A browser opens six connections to a home at most. Over a slow line photos would take them all, and whatever he presses would wait for them.
  const pictures = [];
  let loaders = 0;
  async function loadPictures() {
    if (loaders === 2) return;
    loaders += 1;
    await null;  // until all letters are drawn: the newest picture comes first
    while (pictures.length) {
      const [img, src] = pictures.pop();
      if (!img.isConnected) continue;  // of somebody who is no longer shown
      await new Promise((done) => { img.onload = img.onerror = done; img.src = src; });
    }
    loaders -= 1;
  }

  function renderLetters() {
    const feed = $("chat-feed");
    const known = new Map([...feed.children].map((node) => [node.dataset.key, node]));
    const rows = [];
    const row = (key, draw) => {
      const node = known.get(key) || draw();
      node.dataset.key = key;
      rows.push(node);
    };
    const b = overview?.being || { name: "Anima", status: "sleeping" };
    const bName = b.name || "Anima";
    const initial = initialOf(bName);
    const msgs = [];
    const replies = commandReplies.filter((r) => r.being_id === activeBeingId);
    for (const m of overview?.messages || []) {  // a reply of the home stays between the letters where it was given
      while (replies.length && m.id > replies[0].after) msgs.push(replies.shift());
      msgs.push(m);
    }
    msgs.push(...replies);

    if (overview?.first_letter < overview?.messages?.[0]?.id) {
      row(`older ${lang}`, () => el("div", { class: "msg-row system" },
        el("button", { type: "button", class: "btn small ghost", text: t("older_letters"), onclick: (ev) => runButtonAction(ev, loadOlderLetters) })));
    }
    if (!msgs.length) {
      row(`empty ${lang} ${bName} ${greetingForHour()}`, () => el(
        "div",
        { class: "chat-empty" },
        el("div", { class: "empty-orb", text: initial }),
        el("h2", { text: `${greetingForHour()} — ${bName}` }),
        el("p", { text: t("no_messages") }),
        el(
          "div",
          { class: "starter-grid" },
          el("button", { type: "button", class: "starter-chip", text: `◈ ${t("starter_briefing")}`, onclick: () => sendQuickPrompt("/briefing") }),
          el("button", {
            type: "button",
            class: "starter-chip",
            text: `✦ ${t("starter_critique")}`,
            onclick: () => sendQuickPrompt(lang === "uk" ? "Ось моя ідея — розбери її критично і скажи прямо, де слабкі місця: " : "Here is an idea — stress-test it honestly and tell me where it's weak: "),
          }),
          el("button", { type: "button", class: "starter-chip", text: `◉ ${t("starter_status")}`, onclick: () => sendQuickPrompt("/status") }),
          el("button", { type: "button", class: "starter-chip", text: `⬡ ${t("starter_mcp")}`, onclick: () => openSettings("mcp") }),
        ),
      ));
    }

    const ttsReady = Boolean(homeState?.tts?.configured);
    const drawLetter = (m) => {
      const role = m.sender_type === "creator" ? "creator" : (m.sender_type === "system" ? "system" : "being");
      const who = role === "creator" ? t("creator") : (role === "system" ? t("system") : bName);
      const when = localTime(m.created_at);
      const meta = el("div", { class: "msg-meta" }, el("strong", { text: who }), el("span", { text: when }));

      if (role === "being" && m.id && ttsReady) {
        const playBtn = el("button", {
          type: "button",
          class: "btn small ghost",
          text: t("listen"),
          onclick: async () => {
            const before = activeAudio;
            if (before) {
              before.stop();
              if (before.button === playBtn) return;  // else go on with this letter
            }
            const audio = new Audio();
            audio.load();  // still within the click. Else Safari refuses to play what has come only seconds later
            const request = new AbortController();
            let url;
            audio.button = playBtn;
            audio.stop = () => {
              request.abort();
              audio.pause();
              if (url) URL.revokeObjectURL(url);
              url = null;
              playBtn.textContent = t("listen");
              if (activeAudio === audio) activeAudio = null;
            };
            audio.addEventListener("ended", audio.stop);
            activeAudio = audio;
            playBtn.textContent = t("playing");
            try {
              // Each request can spend voice credits. Use the same response
              // for playback and for explaining a refusal.
              const answer = await fetch(`/api/tts/${m.id}`, { signal: request.signal });
              if (!answer.ok) {
                const reason = await answer.json().catch(() => null);
                throw new Error(reason?.error || t("no_connection"));
              }
              const sound = await answer.blob();
              if (activeAudio !== audio) return;
              url = URL.createObjectURL(sound);
              audio.src = url;
              await audio.play();
            } catch (err) {
              if (activeAudio !== audio) return;  // stopped before it began
              audio.stop();
              showToast(err.name === "TypeError" ? t("no_connection") : err.message || t("action_failed"));
            }
          },
        });
        meta.appendChild(playBtn);
      }

      const contentNode = role === "being" ? renderMarkdown(m.content) : el("div", { class: "md-body", text: m.content });
      const atts = Array.isArray(m.attachments) ? m.attachments : [];
      const imgBox = el("div", { class: "msg-images" });
      atts.forEach((a, n) => {
        if (!a?.filename) return;
        const sent = `/api/messages/${m.id}/files/${n}`;
        const refusal = async (path = sent) => {  // she may have changed or removed the file since, and only the answer itself says so
          const res = await fetch(path);
          if (!res.ok) return (await res.json()).error;
          res.body?.cancel();
          return "";
        };
        if (a.kind === "image" || (a.kind === "room_file" && /^image\/(png|jpeg|webp)$/.test(a.mime_type))) {
          const src = a.kind === "image" ? `/api/media/${encodeURIComponent(a.filename)}` : sent;
          let tries = 0;
          const load = () => { pictures.push([img, tries ? `${src}?again` : src]); tries += 1; loadPictures(); };  // Safari does not ask twice for one address
          const img = el("img", { class: "msg-img", alt: a.filename,
            onerror: async () => {
              if (!img.isConnected) return;
              const why = await refusal(src).catch(() => null);
              if (why === "" && tries < 2) return load();  // the line was broken for a moment
              if (why === null) img.closest(".msg-row").dataset.key = "";  // it still is, and the next refresh draws the letter anew
              const name = el("span", { class: "msg-file", text: `📎 ${a.filename}${why && a.kind !== "image" ? ": " + why : ""}` });
              img.replaceWith(name);
              name.dispatchEvent(new Event("load"));  // it needs room, too
            } });
          imgBox.append(img);
          load();
        } else if (a.kind === "room_file") {
          imgBox.append(el("a", { class: "msg-file", href: sent, download: a.filename, text: `📎 ${a.filename}`,
            onclick: () => refusal().then((why) => why && showToast(why)).catch(() => showToast(t("no_connection"))) }));
        } else {
          imgBox.append(el("span", { class: "msg-file", text: `📎 ${a.filename}` }));
        }
      });

      let bubble;
      if (role === "being") {
        bubble = el(
          "div",
          { class: "msg being" },
          el("div", { class: "msg-avatar", text: initial }),
          el("div", { class: "msg-content-col" }, meta, contentNode, imgBox.children.length ? imgBox : null),
        );
      } else {
        bubble = el("div", { class: "msg " + role }, meta, contentNode, imgBox.children.length ? imgBox : null);
      }
      return el("div", { class: "msg-row " + role }, bubble);
    };
    for (const m of msgs) {
      row(JSON.stringify([m.id ?? m.created_at, lang, bName, ttsReady, m.sender_type, m.created_at, m.content, m.attachments]), () => drawLetter(m));
    }

    if (b.status === "awake" || b.status === "dreaming") {
      row(`awake ${lang} ${bName}`, () => el(
        "div",
        { class: "thinking-pill" },
        el("div", { class: "thinking-dots" }, el("span"), el("span"), el("span")),
        el("span", { text: `${bName}: ${t("waking_now")}` }),
      ));
    }

    if (activeAudio && !rows.some((node) => node.contains(activeAudio.button))) activeAudio.stop();  // nothing else would stop it
    // Rows that have not changed stay in place, with the selected text and the sound that plays in them.
    const newest = rows.filter((node) => node.querySelector(".msg")).at(-1);
    const newestId = String(msgs.at(-1)?.id ?? msgs.at(-1)?.created_at);
    const arrived = newest && feed.dataset.newest !== newestId;  // not only drawn anew, in another language
    const other = feed.dataset.being !== activeBeingId;
    feed.dataset.being = activeBeingId;
    feed.dataset.newest = newestId;
    const top = feed.getBoundingClientRect().top;
    const reading = followLetters || other ? null
      : rows.find((node) => node.querySelector(".msg") && node.isConnected && node.getBoundingClientRect().bottom > top);
    const stood = reading?.getBoundingClientRect().top;
    for (const node of [...feed.children]) if (!rows.includes(node)) node.remove();
    rows.forEach((node, at) => { if (feed.children[at] !== node) feed.insertBefore(node, feed.children[at] || null); });
    if (reading) feed.scrollTop += reading.getBoundingClientRect().top - stood;  // Safari does not do this by itself
    for (const node of rows) if (node.offsetHeight) node.dataset.height ??= node.offsetHeight;  // its pictures may come later
    if (other || (arrived && !newest.classList.contains("being"))) toNewestLetter();
    else if (followLetters) keepNewestLetter();
    else if (arrived && activeTab === "letters") showToast(t("letter_below"));
  }

  async function loadOlderLetters() {
    const first = overview.messages[0].id;
    const older = await api(`/api/beings/${encodeURIComponent(activeBeingId)}/letters?before=${first}`);
    if (overview.messages[0]?.id !== first) return;  // somebody else is shown by now
    overview.messages.unshift(...older.messages);
    renderLetters();
  }

  function renderMind() {
    const panel = $("panel-mind");
    panel.replaceChildren();
    const b = overview?.being;
    if (!b) return;
    const id = b.identity || {};
    const st = b.state || {};

    const addCard = (title, content) => {
      if (!content || (Array.isArray(content) && !content.length)) return;
      const body = Array.isArray(content) ? content.map((x) => `• ${x}`).join("\n") : String(content);
      panel.appendChild(el("div", { class: "card", "data-key": title }, el("h3", { text: title }), el("p", { class: "card-text", text: body })));
    };

    addCard(t("self_who"), id.narrative || "—");
    addCard(t("self_voice"), id.voice || "—");
    addCard(t("self_values"), id.values);
    addCard(t("self_rules"), id.rules);
    addCard(t("self_languages"), id.languages);
    addCard(t("self_inclinations"), id.inclinations);
    addCard(t("self_threads"), st.focus_threads);
    addCard(t("self_anchors"), id.voice_anchors);

    if (overview.relationships?.length) {
      const lines = overview.relationships.map(
        (r) => `${r.from_name} → ${r.to_name}: ${r.proposed_kind} (${stateWord(r.status)})${r.note ? " — " + r.note : ""}`,
      );
      addCard(t("self_relationships"), lines);
    }
    if (overview.feeds?.length) {
      const flines = overview.feeds.map((f) => `${f.title || f.url} (${f.url})`);
      addCard(t("self_feeds"), flines);
    }
  }

  // A long text has a scroll bar of its own. After something is drawn anew he goes on reading where he was.
  function placesIn(box) {
    const at = (node) => `${entryOf(node)} ${[...(node.closest("[data-key]") || box).querySelectorAll(".code-view")].indexOf(node)}`;
    const places = new Map([...box.querySelectorAll(".code-view")].filter((node) => node.scrollTop).map((node) => [at(node), node.scrollTop]));
    return () => { for (const node of places.size ? box.querySelectorAll(".code-view") : []) node.scrollTop = places.get(at(node)) || 0; };
  }

  // What stands in an entry is fetched when he opens it, and again after each refresh, which opens it anew.
  function fillWhenOpen(entry, known, id, kind, views) {
    let shown;
    const show = () => {
      const goOn = placesIn(entry);
      entry.replaceChildren(entry.firstChild, ...views(shown = known.get(id)));
      goOn();
    };
    if (known.has(id)) show();
    const address = `/api/beings/${encodeURIComponent(activeBeingId)}/${kind}/${id}`;
    entry.addEventListener("toggle", () => {
      if (!entry.open) return;
      api(address).then((answer) => {
        known.set(id, answer);
        if (JSON.stringify(answer) !== JSON.stringify(shown)) show();
      }).catch((err) => showToast(err.message));
    });
  }

  const wholeNotes = new Map();  // those that he has opened

  function renderNotes() {
    const panel = $("panel-notes");
    panel.replaceChildren();
    const notes = overview?.notes || [];
    if (!notes.length) {
      panel.appendChild(el("p", { class: "muted", text: t("no_notes") }));
      return;
    }
    for (const n of notes) {
      const card = el(
        "div",
        { class: "card", "data-key": `note${n.id}` },
        el("h3", { text: n.title }),
        el("p", { class: "muted", text: localTime(n.updated_at) }),
        renderMarkdown(n.content),
      );
      const add = (part, summary, views) => {
        const det = el("details", { "data-key": `note${n.id}-${part}` }, el("summary", { text: summary }));
        fillWhenOpen(det, wholeNotes, n.id, "notes", views);
        card.appendChild(det);
      };
      if (n.whole) add("whole", `${t("whole_note")} (${n.whole})`, (note) => [renderMarkdown(note.content)]);
      if (n.versions) add("versions", `${t("versions")} (${n.versions})`, (note) => note.versions.map((v) =>
        el("pre", { class: "code-view", text: `[${localTime(v.saved_at)}]\n${v.content}` })));
      panel.appendChild(card);
    }
  }

  function renderPositions() {
    const panel = $("panel-positions");
    panel.replaceChildren();

    panel.appendChild(el("h3", { text: t("positions_heading") }));
    const pos = overview?.positions || [];
    if (!pos.length) {
      panel.appendChild(el("p", { class: "muted", text: t("no_positions") }));
    } else {
      for (const p of pos) {
        const pct = Math.round((p.confidence || 0) * 100);
        const body = [`${p.stance}\n\n${p.reasoning}`, ...[["counterargument", p.counterargument], ["held_before", p.held_before], ["changed_by", p.changed_by]]
          .filter(([, said]) => said).map(([name, said]) => `${t(name)}: ${said}`)].join("\n\n");
        panel.appendChild(
          el("div", { class: "card", "data-key": `position${p.id}` }, el("h3", { text: `${p.topic} (${pct}%)` }), el("p", { class: "card-text", text: body })),
        );
      }
    }

    const mmodels = overview?.mental_models || [];
    if (mmodels.length) {
      panel.appendChild(el("h3", { text: t("mental_models_heading") }));
      for (const mm of mmodels) {
        const pct = Math.round((mm.confidence || 0.7) * 100);
        panel.appendChild(
          el(
            "div",
            { class: "card", "data-key": `model${mm.id}` },
            el(
              "div",
              {},
              el("strong", { text: mm.subject }),
              " ",
              el("span", { class: "badge", text: `${pct}%` }),
              el("span", { class: "badge", text: `${mm.evidence_count || 1}x` }),
              el("span", { class: "muted", text: localTime(mm.updated_at) }),
            ),
            el("p", { class: "card-text", text: mm.summary }),
            mm.caveat ? el("p", { class: "muted", text: `${t("open_check")}: ${mm.caveat}` }) : null,
          ),
        );
      }
      sayOlder(panel, "mental_models");
    }

    panel.appendChild(el("h3", { text: t("memories_heading") }));
    const mems = overview?.memories || [];
    if (!mems.length) {
      panel.appendChild(el("p", { class: "muted", text: t("no_memories") }));
    } else {
      for (const m of mems) {
        panel.appendChild(
          el(
            "div",
            { class: "card", "data-key": `memory${m.id}` },
            el(
              "div",
              {},
              el("span", { class: "badge", text: m.kind }),
              el("span", { class: "badge", text: `★ ${m.importance}` }),
              m.superseded_by ? el("span", { class: "badge", text: `${t("superseded")} → #${m.superseded_by}` }) : null,
              el("span", { class: "muted", text: localTime(m.created_at) }),
            ),
            el("p", { class: "card-text", text: m.content }),
          ),
        );
      }
      sayOlder(panel, "memories");
    }
  }

  function sayOlder(panel, name) {
    if (overview?.older?.[name]) panel.appendChild(el("p", { class: "muted", text: `${t("older_entries")}: ${overview.older[name]}` }));
  }

  const wakingSteps = new Map();  // of the wakings that he has opened

  function stepText(step) {
    if (step.role === "tool") return `← ${step.tool_name || "tool"}: ${step.content}`;
    return [step.thinking && `[thinking]\n${step.thinking}`, step.text, ...step.tool_calls.map((tc) => `→ ${tc.name}(${JSON.stringify(tc.arguments)})`)]
      .filter(Boolean).join("\n\n");
  }

  function renderJournal() {
    const panel = $("panel-journal");
    panel.replaceChildren();
    const eps = overview?.episodes || [];
    if (!eps.length) {
      panel.appendChild(el("p", { class: "muted", text: t("no_episodes") }));
      return;
    }
    for (const ep of eps) {
      const card = el(
        "div",
        { class: "card", "data-key": `waking${ep.id}` },
        el(
          "div",
          {},
          el("strong", { text: `#${ep.id} · ${ep.trigger}` }),
          " ",
          el("span", { class: "badge", text: stateWord(ep.status) }),
          el("span", { class: "badge", text: ep.model }),
          el("span", { class: "muted", text: localTime(ep.started_at) }),
        ),
        el("p", { class: "card-text", text: ep.summary || t("in_progress") }),
      );
      if (ep.steps) {
        const det = el("details", {}, el("summary", { text: `${t("inner_thought")} & ${t("tool_call")} (${t("steps")}: ${ep.steps})` }));
        fillWhenOpen(det, wakingSteps, ep.id, "wakings", (waking) => waking.steps.map(stepText).filter(Boolean)
          .map((text) => el("pre", { class: "code-view", text })));
        card.appendChild(det);
      }
      panel.appendChild(card);
    }
    sayOlder(panel, "episodes");
  }

  const openFiles = new Map();  // what somebody is reading in a room
  function renderRoom() {
    const panel = $("panel-room");
    panel.replaceChildren();
    const files = overview?.room_files || [];
    if (!files.length) {
      panel.appendChild(el("p", { class: "muted", text: t("no_room_files") }));
      return;
    }
    for (const f of files) {
      const key = `${activeBeingId}/${f.path}`;
      const box = el("div");
      const show = ({ content, picture, shown, size }) => {
        const goOn = placesIn(box);
        box.replaceChildren(picture ? el("img", { src: picture, alt: f.path }) : el("pre", { class: "code-view", text: content }));
        if (shown) box.append(el("p", { class: "muted", text: `${t("file_cut")} ${shown.toLocaleString()} / ${size.toLocaleString()} B.` }));
        goOn();
      };
      const read = async () => {
        openFiles.set(key, await api(`/api/beings/${encodeURIComponent(activeBeingId)}/room?path=${encodeURIComponent(f.path)}`));
        show(openFiles.get(key));
      };
      if (openFiles.has(key)) {
        show(openFiles.get(key));
        read().catch(() => {});  // it may have been written since
      }
      const btn = el("button", {
        type: "button",
        class: "btn small ghost",
        text: t("read"),
        onclick: (ev) => runButtonAction(ev, async () => {
          if (openFiles.delete(key)) box.replaceChildren();
          else await read();
        }),
      });
      panel.appendChild(
        el("div", { class: "card", "data-key": key }, el("div", { class: "section-row" }, el("strong", { text: `${f.path} (${f.size} B)` }), btn), box),
      );
    }
    if (overview.older_files) panel.appendChild(el("p", { class: "muted", text: `${t("older_files")}: ${overview.older_files}` }));
  }

  function renderAnimals() {
    const panel = $("panel-animals");
    panel.replaceChildren();
    panel.appendChild(el("p", {
      class: "muted",
      text: homeState?.jev_configured ? `● ${t("animals_engine_jev")}` : `○ ${t("animals_engine_rule")}`,
    }));
    const animals = overview?.animals || homeState?.animals || [];
    if (!animals.length) {
      panel.appendChild(el("p", { class: "muted", text: t("no_animals") }));
      return;
    }
    for (const a of animals) {
      const temps = (a.temperament || []).join(", ");
      const bonds = (a.bonds || []).map((b) => `${b.being_name || b.being_id}: ${Number(b.bond).toFixed(1)}/10`).join(" · ");
      const card = el(
        "div",
        { class: "card", "data-key": `animal${a.id ?? a.name}` },
        el(
          "div",
          { class: "section-row" },
          el("h3", { text: `${a.name} (${a.species})` }),
          el("span", { class: "badge", text: `${a.doing} · ${t("animal_by")} ${a.last_by}` }),
        ),
        el("p", {
          class: "muted",
          text: `${temps}${a.adopted_by_name ? ` · ${t("animal_adopted")} ${a.adopted_by_name}` : ""}${bonds ? ` · ${t("animal_bonds")}: ${bonds}` : ""}`,
        }),
        el("p", {
          class: "card-text",
          text: ["mood", "energy", "hunger"].map((k) => `${t("animal_" + k)} ${Number(a[k]).toFixed(1)}/10`).join(" · "),
        }),
      );
      if (a.recent_events?.length) {
        const det = el("details", {}, el("summary", { text: `${t("animal_events")} (${a.recent_events.length})` }));
        for (const ev of a.recent_events) {
          det.appendChild(el("pre", { class: "code-view", text: `[${localTime(ev.created_at)} · ${ev.by}] ${ev.summary}` }));
        }
        card.appendChild(det);
      }
      panel.appendChild(card);
    }
  }

  // A refresh comes with every event in the home. It must not close, move or take away what somebody is using.
  const drawn = new Map();
  const entryOf = (node) => node.closest("[data-key]")?.dataset.key;

  // Finds a control again after its list was drawn anew: by its entry and its number there, as its text may have changed.
  function refind(node) {
    const box = [...drawn.keys()].find((part) => part.contains(node));
    const entry = entryOf(node);
    const controls = () => (box && entry ? [...box.querySelectorAll("button, summary")].filter((one) => entryOf(one) === entry) : []);
    const at = controls().indexOf(node);
    return () => (node.isConnected ? node : controls()[at]);
  }

  // What he has marked to copy stays marked, as long as its entry says the same.
  function markIn(box) {
    const marked = getSelection();
    const end = (node, at) => {
      const entry = box.contains(node) && (node.closest ? node : node.parentElement)?.closest("[data-key]");
      if (!entry) return null;
      const way = [];
      for (let one = node; one !== entry; one = one.parentNode) way.unshift([...one.parentNode.childNodes].indexOf(one));
      return { key: entry.dataset.key, text: entry.textContent, way, at };
    };
    const ends = marked.isCollapsed ? [] : [end(marked.anchorNode, marked.anchorOffset), end(marked.focusNode, marked.focusOffset)];
    if (!ends[0] || !ends[1]) return () => {};
    return () => {
      const again = ends.map(({ key, text, way }) => {
        const entry = [...box.querySelectorAll("[data-key]")].find((node) => node.dataset.key === key);
        return entry?.textContent === text ? way.reduce((node, n) => node?.childNodes[n], entry) : null;
      });
      if (again[0] && again[1]) getSelection().setBaseAndExtent(again[0], ends[0].at, again[1], ends[1].at);
    };
  }

  // The entry whose button was under his mouse, if a list could not keep it there or if it is a line at the top that has gone.
  let jumped = null;

  function redraw(box, data, draw) {
    const now = JSON.stringify([lang, activeBeingId, data]);
    if (drawn.get(box) === now) return;
    drawn.set(box, now);
    const open = new Set([...box.querySelectorAll("details[open]")].map(entryOf));
    const focused = box.contains(document.activeElement) && refind(document.activeElement);
    // The entry whose button is under his mouse keeps its place, or else the first one that he sees, also if one comes or goes above it.
    const scroller = box.querySelector(".settings-pane.active") || box;
    const top = scroller.scrollTop > 0 || open.size ? scroller.getBoundingClientRect().top : Infinity;
    const aimed = box.querySelector("button:hover, summary:hover, select:hover, input:hover");
    const aim = aimed ? entryOf(aimed) : undefined;
    const spot = aimed?.getBoundingClientRect();
    const entries = () => [...box.querySelectorAll("[data-key]")].map((node) => [node.dataset.key, node.getBoundingClientRect()]);
    const stood = entries().filter(([key, at]) => key === aim || at.bottom > top).sort(([one], [other]) => (other === aim) - (one === aim));
    const goOn = placesIn(box);
    const mark = markIn(box);
    draw();
    for (const node of box.querySelectorAll("details")) node.open = open.has(entryOf(node));
    goOn();
    mark();
    const placed = new Map(entries());
    const still = stood.find(([key]) => placed.has(key));
    if (still) scroller.scrollTop += placed.get(still[0]).top - still[1].top;
    if (aim && Math.abs((new Map(entries()).get(aim)?.top ?? Infinity) - stood[0][1].top) > 4) jumped = { aim, spot, at: Date.now() };
    if (focused) focused()?.focus({ preventScroll: true });
  }

  // A button that is exchanged between press and release would swallow the click. Not every release is reported.
  let drawAt = 0;
  let drawLater = null;
  document.addEventListener("pointerdown", () => { drawAt = Date.now() + 2000; }, true);
  for (const end of ["pointerup", "pointercancel"]) document.addEventListener(end, () => { drawAt = Date.now() + 50; }, true);

  // The second tap of two can hit a button that has just come under his finger: that of the next request, or "Send" below the settings that he has saved.
  // For a second it does not count there. `detail` does not tell, because with a finger some browsers call each tap the first one.
  let tap = null;
  let slipped = false;
  new MutationObserver(() => { if (tap && !tap.gone && !tap.on.getClientRects().length) tap.gone = Date.now(); })
    .observe(document.body, { subtree: true, childList: true, attributes: true });
  document.addEventListener("click", (ev) => {
    slipped = ev.detail > 0 && (tap?.gone && !tap.on.contains(ev.target) && Date.now() - tap.gone < 1000
      && Math.hypot(ev.clientX - tap.x, ev.clientY - tap.y) < 40
      || jumped && Date.now() - jumped.at < 1000 && entryOf(ev.target) !== jumped.aim
      && ev.clientX >= jumped.spot.left && ev.clientX <= jumped.spot.right && ev.clientY >= jumped.spot.top && ev.clientY <= jumped.spot.bottom);
    const on = ev.detail && ev.target.closest("button, dialog");  // 0 with the keyboard
    if (!slipped) tap = on && { on, x: ev.clientX, y: ev.clientY };
  }, true);

  function renderAll() {
    clearTimeout(drawLater);
    if (Date.now() < drawAt) {
      drawLater = setTimeout(renderAll, 50);
      return;
    }
    const act = activityData;
    const shown = homeState?.beings?.find((b) => b.id === activeBeingId);
    if (activeTab === "letters" && shown && isUnread(shown)) markSeen([shown]);
    const unread = (homeState?.beings || []).filter(isUnread);
    document.querySelector('[data-tab="letters"]').classList.toggle("unread", unread.includes(shown));
    $("btn-toggle-sidebar").classList.toggle("unread", unread.some((b) => b !== shown));
    redraw($("beings-list"), [homeState?.beings, unread.map((b) => b.id)], renderBeings);
    renderHeader();
    renderLetters();
    redraw($("panel-mind"), [overview?.being?.identity, overview?.being?.state?.focus_threads, overview?.relationships, overview?.feeds], renderMind);
    redraw($("panel-activity"), [act, act?.being_id === requestedBeingId], renderActivity);
    redraw($("panel-notes"), overview?.notes, renderNotes);
    redraw($("panel-positions"), [overview?.positions, overview?.mental_models, overview?.memories, overview?.older], renderPositions);
    redraw($("panel-journal"), [overview?.episodes, overview?.older], renderJournal);
    redraw($("panel-animals"), [homeState?.jev_configured, overview?.animals || homeState?.animals], renderAnimals);
    redraw($("panel-room"), [overview?.room_files, overview?.older_files], renderRoom);
    renderApprovalBanner();
    if ($("settings-dialog")?.open) redraw($("settings-form"), [homeState, act?.monitors, act?.email_triage], renderSettingsDynamicLists);
  }

  function formatApprovalPayload(item) {
    const p = item?.payload;
    if (!p || typeof p !== "object" || !Object.keys(p).length) return "";
    if (item.action_type === "google_mcp") return String(p.question || "");
    if (item.action_type === "send_email") {
      const sender = String(p.from || "(unverified)");
      let to = String(p.to || "(missing)");
      const subj = String(p.subject || "(no subject)");
      const body = String(p.body || "");
      let server = to.split("@").pop().split(">")[0].trim();
      if (/[^\x00-\x7f]/.test(server)) {  // support@apple.com with a Cyrillic letter in it
        try { server = new URL(`http://${server}`).hostname; } catch (_) { /* then as it stands */ }
        to += ` (${t("approve_lookalike").replace("{server}", server)})`;
      }
      return `From: ${sender} | To: ${to} | Subject: ${subj}\n${body}`;
    }
    const holds = p.holds_home ? `\n${t("approve_holds_home")}` : "";
    if (item.action_type === "register_mcp") {
      // Quoted, an argument with spaces or line breaks cannot pass for something else.
      const shown = (part) => (/^[\w@%+=:,./~-]+$/.test(part) ? part : JSON.stringify(part));
      const tgt = p.transport === "http" ? String(p.url || "") : [p.command || "", ...(p.args || [])].map((x) => shown(String(x))).join(" ");
      const envs = (p.env_keys || []).join(", ") || "(none)";
      const priv = (p.allow_private ? " | allow_private=true" : "")
        + (p.social ? " | social visit (clean bag)" : "")
        + (p.replaces ? " | replaces the existing server of this name" : "");
      const allowed = Array.isArray(p.allowed_beings) && p.allowed_beings.length ? `only ${p.allowed_beings.join(", ")}` : "all residents";
      const headers = Object.entries(p.headers || {}).map(([name, key]) => `${name}<-$${key}`).join(", ");
      return `MCP for ${allowed}: ${p.name || "?"} (${p.transport || "stdio"}${priv})\nTarget: ${tgt}${holds}\nEnv keys: ${envs}${headers ? `\nHeaders: ${headers}` : ""}${p.transport === "http" ? "" : `\n${t("approve_command")}`}`;
    }
    if (item.action_type === "add_connector") {
      const note = p.kind === "calendar_cli_cmd" ? `\n${t("approve_command")}` : "";
      return `Connector (${p.kind || "?"}): ${p.value || ""}${holds}${p.replaces ? `\nReplaces: ${p.replaces}` : ""}${note}`;
    }
    try {
      return "Payload: " + JSON.stringify(p);
    } catch (_) {
      return "";
    }
  }

  async function runButtonAction(ev, fn) {
    if (ev?.detail > 1 || slipped) return;  // the second half of a double click may hit a button that has just appeared
    const btn = ev?.currentTarget;
    const again = btn && btn === document.activeElement && refind(btn);
    const work = `${btn?.id} ${activeBeingId}`;
    working.add(work);
    if (btn) btn.disabled = true;  // which takes the focus from it
    try {
      await fn();
    } catch (err) {
      showToast(err?.message || t("action_failed"));
    } finally {
      working.delete(work);
      if (btn) btn.disabled = false;
      updateResidentControls();
      if (again && document.activeElement === document.body) again()?.focus({ preventScroll: true });
    }
  }

  async function approveAction(id) {
    try {
      const result = await api(`/api/approvals/${id}/approve`, { method: "POST", body: "{}" });
      showToast("#" + id + " · " + (result.result || stateWord(result.status)));
    } finally {
      await loadState();
    }
  }

  async function rejectAction(id) {
    try {
      await api('/api/approvals/' + id + '/reject', { method: "POST", body: "{}" });
      showToast(`#${id} · ${t("rejected")}`);
    } finally {
      await loadState();
    }
  }

  function renderApprovalBanner() {
    const banner = $("approval-banner");
    if (!banner) return;
    const pending = homeState?.pending_approvals || [];
    if (!pending.length) {
      hideBanner(banner);
      $("approval-banner-text").textContent = "";
      delete $("btn-app-approve").dataset.id;
      delete $("btn-app-reject").dataset.id;
      return;
    }
    // A refresh must never retarget a held pointer or focused button.
    const current = $("btn-app-approve").dataset.id;
    const top = pending.find(item => String(item.id) === current) || pending[0];
    const owner = homeState.beings.find(b => b.id === top.being_id);
    const requester = owner ? owner.name + " (" + owner.id + ")" : top.being_id;
    const detail = formatApprovalPayload(top);
    $("approval-banner-text").textContent = detail
      ? `🛡️ ${requester} #${top.id} [${top.action_type}] ${top.summary} — ${detail}`
      : `🛡️ ${requester} #${top.id} [${top.action_type}] ${top.summary}`;
    if (current !== String(top.id)) {
      for (const action of ["approve", "reject"]) {
        const button = $("btn-app-" + action);
        const next = button.cloneNode(true);
        next.disabled = false;
        next.dataset.id = String(top.id);
        next.addEventListener("click", ev => runButtonAction(ev, async () => {
          if (!next.isConnected || banner.hidden || next.dataset.id !== String(top.id)) return;
          if (action === "approve") return approveAction(top.id);
          await rejectAction(top.id);
        }));
        button.replaceWith(next);
      }
    }
    showBanner(banner);
  }

  /* Who receives the creator's mail alerts. Empty while there is neither a mailbox nor a mail monitor. */
  function triageRoute(act) {
    const mail = act?.email_triage;
    if (!mail || !((mail.enabled && mail.configured) || act.monitors?.some((m) => m.kind === "email_triage"))) return "";
    if (!mail.enabled) return t("check_triage_disabled");
    if (!mail.configured) return t("check_disabled");
    const owner = act.beings?.find((b) => b.id === mail.owner);
    return `${t("triage_route")} · ${owner ? `${owner.name} (${owner.id})` : mail.owner}`;
  }

  async function requestBriefing(id) {
    if (!id || id !== requestedBeingId || id !== activeBeingId) return;
    const r = await api("/api/briefing", { method: "POST", body: JSON.stringify({ being_id: id, async: true }) });
    showToast(`${t("briefing_queued")}${r.day ? ` (${r.day})` : ""}`);
    await loadState();
  }

  async function checkMonitor(m) {
    const result = await api(`/api/monitors/${m.id}/check`, { method: "POST", body: "{}" });
    const state = result.state || {};
    const skipped = state.skipped || state.last_poll?.skipped;
    const issue = state.last_error || state.error || (state.warnings || state.last_poll?.warnings || []).join(" ");
    const outcome = skipped ? t("check_" + skipped) : state.down ? t("check_down")
      : issue ? t("check_issue") : t("check_ok");
    showToast([m.name, outcome, issue].filter(Boolean).join(" · "));
    await loadState();
  }

  // What is wrong with a monitor that is on, for its owner to see at a glance
  function troubleOf(m) {
    if (!m.enabled) return "";
    return m.last_state?.down ? [t("check_down"), m.last_state.error].filter(Boolean).join(": ") : m.problem;
  }

  // The lines around a text from outside are for the resident.
  const plainAlert = (text) => String(text || "").replace(/<\/?untrusted_[a-z_]+[^<>]*>/g, "").trim();

  function renderActivity() {
    const panel = $("panel-activity");
    if (!panel) return;
    panel.replaceChildren();
    const act = activityData;
    if (!act) {
      panel.appendChild(el("p", { class: "muted", text: "…" }));
      return;
    }

    const isPaused = Boolean(act.paused);
    const status = act.being?.status || "sleeping";
    const bar = el(
      "div",
      { class: "activity-header-bar card", "data-key": act.being_id },
      el(
        "div",
        { class: "row" },
        el("span", { class: "badge " + (isPaused ? "urgent" : "ok"),  // who is awake goes on to the end of her waking
          text: [isPaused && t("status_paused"), (!isPaused || status !== "sleeping") && t("status_" + status)].filter(Boolean).join(" · ") }),
        el("strong", { text: act.being?.name || act.being_id }),
        el("span", { class: "muted", text: act.being?.next_wake_at && !isPaused ? `${t("next_wake")}: ${localTime(act.being.next_wake_at)}` : "" }),
      ),
      el(
        "div",
        { class: "row" },
        el("button", {
          type: "button",
          class: "btn small " + (isPaused ? "primary" : "ghost"),
          text: isPaused ? t("resume") : t("pause"),
          onclick: (ev) => runButtonAction(ev, async () => {
            await api("/api/pause", { method: "POST", body: JSON.stringify({ paused: !isPaused }) });
            await loadState();
          }),
        }),
        el("button", {
          type: "button",
          class: "btn small ghost",
          id: "btn-briefing",
          text: t("trigger_briefing"),
          disabled: requestedBeingId !== act.being_id ? "" : null,
          onclick: (ev) => runButtonAction(ev, () => requestBriefing(act.being_id)),
        }),
      ),
    );
    panel.appendChild(bar);

    const grid = el("div", { class: "activity-grid" });

    // 1. Focus Threads + Creator Habits
    const focusCard = el("div", { class: "card" }, el("h3", { text: t("act_focus") }));
    const threads = act.focus_threads || [];
    if (!threads.length) {
      focusCard.appendChild(el("p", { class: "muted", text: t("act_none") }));
    } else {
      const ul = el("ul", { class: "compact-list" });
      for (const th of threads) ul.appendChild(el("li", { text: th }));
      focusCard.appendChild(ul);
    }
    const tel = act.habits?.telemetry || {};
    const prof = act.habits?.profile || {};
    if (tel.sample_count || Object.keys(prof).length) {
      focusCard.appendChild(el("h4", { class: "subhead", text: t("act_habits") }));
      const qh = tel.quiet_hours || [23, 8];
      focusCard.appendChild(el("p", {
        class: "muted",
        text: `${t("habit_samples")}: ${tel.sample_count || 0} · ${t("habit_quiet")}: ${String(qh[0]).padStart(2, "0")}:00–${String(qh[1]).padStart(2, "0")}:00 · ${t("habit_style")}: ${t(`style_${tel.style_hint || "balanced"}`)}`,
      }));
      if (prof.routines?.length) focusCard.appendChild(el("p", { text: `${t("habit_routines")}: ` + prof.routines.join("; ") }));
      if (prof.life_priorities?.length) focusCard.appendChild(el("p", { text: `${t("habit_priorities")}: ` + prof.life_priorities.join("; ") }));
      if (prof.preferences?.length) focusCard.appendChild(el("p", { text: `${t("habit_preferences")}: ` + prof.preferences.join("; ") }));
      if (prof.open_hypotheses?.length) focusCard.appendChild(el("p", { text: `${t("habit_hypotheses")}: ` + prof.open_hypotheses.join("; ") }));
    }
    grid.appendChild(focusCard);

    // 2. Pending Approvals & Action Results
    const appCard = el("div", { class: "card" }, el("h3", { text: t("act_approvals") }));
    const apps = act.pending_approvals || [];
    if (!apps.length) {
      appCard.appendChild(el("p", { class: "muted", text: t("act_none") }));
    } else {
      for (const a of apps) {
        const payloadPreview = formatApprovalPayload(a);
        const itemEl = el(
          "div",
          { class: "act-item", "data-key": `approval${a.id}` },
          el("div", {}, el("span", { class: "badge urgent", text: `#${a.id} ${a.action_type}` }), " ", el("span", { text: a.summary })),
        );
        if (payloadPreview) {
          itemEl.appendChild(el("pre", { class: "code-view", text: payloadPreview }));
        }
        itemEl.appendChild(
          el(
            "div",
            { class: "row" },
            el("button", {
              type: "button",
              class: "btn small primary",
              text: t("approve"),
              onclick: (ev) => runButtonAction(ev, () => approveAction(a.id)),
            }),
            el("button", {
              type: "button",
              class: "btn small ghost",
              text: t("reject"),
              onclick: (ev) => runButtonAction(ev, () => rejectAction(a.id)),
            }),
          ),
        );
        appCard.appendChild(itemEl);
      }
    }
    // Mail has its own list, in the order in which the deliveries ended.
    const others = (act.recent_approvals || []).filter(
      (a) => a.action_type !== "send_email" && ["executed", "failed"].includes(a.status) && a.result,
    );
    const mailed = act.recent_deliveries ?? (act.recent_approvals || []).filter(
      (a) => a.action_type === "send_email" && ["sending", "executed", "failed", "delivery_unknown"].includes(a.status),
    );
    const deliveries = [...mailed, ...others.slice(0, 5)];
    if (deliveries.length) {
      appCard.appendChild(el("h4", { class: "subhead", text: t("act_email_results") }));
      for (const a of deliveries) {
        appCard.appendChild(el("p", { class: "act-item muted", "data-key": `result${a.id}`, text: `#${a.id} [${a.action_type}] · ${stateWord(a.status)} · ${a.result}` }));
      }
    }
    grid.appendChild(appCard);

    // 3. Background Subagent Tasks
    const taskCard = el("div", { class: "card" }, el("h3", { text: t("act_tasks") }));
    const tasks = act.background_tasks || [];
    if (!tasks.length) {
      taskCard.appendChild(el("p", { class: "muted", text: t("act_none") }));
    } else {
      for (const tk of tasks.filter((job, i) => i < 8 || ["queued", "running"].includes(job.status))) {
        const badgeCls = tk.status === "running" || tk.status === "queued" ? "running" : (tk.status === "done" ? "ok" : "urgent");
        const rowNode = el(
          "div",
          { class: "act-item", "data-key": `task${tk.id}` },
          el("div", {}, el("span", { class: "badge " + badgeCls, text: `#${tk.id} ${stateWord(tk.status)} (${tk.mode === "cli" ? tk.model : `${tk.steps}/${tk.max_steps}`})` }), " ", el("span", { text: tk.goal })),
        );
        if (tk.result_summary) rowNode.appendChild(el("p", { class: "muted", text: tk.result_summary }));
        if (tk.status === "running" || tk.status === "queued") {
          rowNode.appendChild(el("button", {
            type: "button",
            class: "btn small ghost",
            text: t("cancel"),
            onclick: (ev) => runButtonAction(ev, async () => {
              await api(`/api/tasks/${tk.id}/cancel`, { method: "POST", body: "{}" });
              await loadState();
            }),
          }));
        }
        taskCard.appendChild(rowNode);
      }
    }
    grid.appendChild(taskCard);

    // 4. Monitors & Life Signals
    const monCard = el("div", { class: "card" }, el("h3", { text: t("act_monitors") }));
    const mons = act.monitors || [];
    const route = triageRoute(act);
    if (route) {
      monCard.appendChild(el("p", { class: "triage-route", text: route }));
      monCard.appendChild(el("p", { class: "muted", text: t("triage_rule") }));
    }
    if (!mons.length) {
      monCard.appendChild(el("p", { class: "muted", text: t("act_none") }));
    } else {
      for (const m of mons) {
        monCard.appendChild(
          el(
            "div",
            { class: "act-item", "data-key": `monitor${m.id}` },
            el("div", {}, el("span", { class: "badge " + (troubleOf(m) ? "urgent" : m.enabled ? "ok" : ""), text: m.kind }), " ", el("strong", { text: m.name }),
              el("span", { class: "muted", text: ` · ${t("mon_every").replace("#", m.interval_minutes)}${m.enabled ? "" : ` · ${t("fed_off").toLowerCase()}`}` }),
              troubleOf(m) ? el("div", { class: "muted", text: `⚠️ ${troubleOf(m)}` }) : null),
            m.kind === "email_triage" ? el("button", {
              type: "button",
              class: "btn small ghost",
              "data-triage-id": m.id,
              "data-enabled": !!m.enabled,
              text: t(m.enabled ? "triage_off" : "triage_on") + " " + act.being_id,
              onclick: (ev) => runButtonAction(ev, async () => {
                await api(`/api/monitors/${m.id}/toggle`, { method: "POST", body: JSON.stringify({ enabled: !m.enabled }) });
                await loadState();
              }),
            }) : null,
            el("button", {
              type: "button",
              class: "btn small ghost",
              "data-check-id": m.id,
              text: t("check_now"),
              onclick: (ev) => runButtonAction(ev, () => checkMonitor(m)),
            }),
          ),
        );
      }
    }
    const sigs = act.life_signals || [];
    if (sigs.length) {
      monCard.appendChild(el("h4", { class: "subhead", text: t("act_signals") }));
      for (const s of sigs.slice(0, 8)) {
        const state = !s.consumed_at ? "pending" : s.episode_id ? "delivered" : "withdrawn";
        const urgent = state === "pending" && s.severity === "urgent";
        monCard.appendChild(
          el(
            "div",
            { class: "act-item", "data-key": `signal${s.id}` },
            el("div", {}, el("span", { class: "badge " + (urgent ? "urgent" : "ok"), text: `${t("signal_" + state)} · ${s.severity}/${s.category}` }), " ", el("strong", { text: s.title })),
            el("p", { class: "muted", text: `${localTime(s.created_at)} · ${plainAlert(s.summary)}` }),
          ),
        );
      }
    }
    grid.appendChild(monCard);

    // 5. Skills, MCP Servers & Federation Peers
    const skCard = el("div", { class: "card" }, el("h3", { text: t("act_skills") }));
    const skills = act.skills || [];
    if (!skills.length) {
      skCard.appendChild(el("p", { class: "muted", text: t("act_none") }));
    } else {
      for (const sk of skills) {
        skCard.appendChild(el("div", { class: "act-item" }, el("strong", { text: `${sk.name} (${sk.slug})` }), el("p", { class: "muted", text: sk.summary })));
      }
    }
    skCard.appendChild(el("h4", { class: "subhead", text: t("act_peers") }));
    const peers = act.peers || [];
    const mcps = act.mcp_servers || [];
    if (!peers.length && !mcps.length) {
      skCard.appendChild(el("p", { class: "muted", text: t("act_none") }));
    } else {
      for (const p of peers) {
        skCard.appendChild(el("div", { class: "act-item" }, el("strong", { text: `⇄ ${p.name}` }), el("span", { class: "muted", text: p.url })));
      }
      for (const s of mcps) {
        const state = [
          s.transport,
          t("mcp_tools").replace("#", (s.tools_cache || []).length),
          s.social ? t("mcp_social_badge") : "",
          s.enabled ? "" : t("fed_off").toLowerCase(),
          s.last_error && `⚠ ${s.last_error.slice(0, 200)}`,
        ].filter(Boolean).join(" · ");
        skCard.appendChild(el("div", { class: "act-item" }, el("strong", { text: `⬡ MCP: ${s.name}` }), el("span", { class: "muted", text: state })));
      }
    }
    grid.appendChild(skCard);

    // 6. Recent Wakings Timeline
    const epCard = el("div", { class: "card" }, el("h3", { text: t("act_episodes") }));
    const eps = act.recent_episodes || [];
    if (!eps.length) {
      epCard.appendChild(el("p", { class: "muted", text: t("act_none") }));
    } else {
      for (const ep of eps.slice(0, 10)) {
        epCard.appendChild(
          el(
            "div",
            { class: "act-item" },
            el("div", {}, el("span", { class: "badge", text: `#${ep.id} ${ep.trigger}` }), " ", el("span", { class: "muted", text: `${localTime(ep.started_at)} · ${t("steps")}: ${ep.steps} · ${ep.mood || "-"}` })),
            el("p", { text: ep.summary || t(ep.status === "running" ? "in_progress" : "quiet_waking") }),
          ),
        );
      }
    }
    grid.appendChild(epCard);

    panel.appendChild(grid);
  }

  async function askState() {
    const version = ++stateVersion;
    const state = await api("/api/state");
    if (version > stateShown) [stateShown, homeState] = [version, state];  // an older answer can come later
    return homeState;
  }

  async function loadState() {
    const load = ++loads;
    const state = await askState();
    if (load !== loads) return;
    if (!seenLetters()) markSeen(state.beings);  // the first visit
    if (!localStorage.getItem("anima_ui_lang") && homeState.ui_language) {
      lang = homeState.ui_language;
    }
    applyI18n();
    const id = state.beings.some(b => b.id === requestedBeingId) ? requestedBeingId : state.beings[0]?.id;
    if (id) await loadBeing(id);
  }

  let live = ["connected", ""];
  function showLive(key = live[0], more = live[1]) {
    live = [key, more];
    $("live-status").textContent = [key && t(key === "connected" && homeState?.paused ? "home_paused" : key), more].filter(Boolean).join(": ");
  }

  function updateResidentControls() {
    const blocked = !overview || activeBeingId !== requestedBeingId;
    for (const id of ["chat-input", "btn-send", "btn-attach-image", "open-model-modal",
      "btn-slash-trigger", "btn-wake", "btn-quick-briefing", "btn-dream", "btn-lora", "btn-train-lora",
      "btn-briefing", "btn-add-monitor"]) {
      const control = $(id);
      if (control) control.disabled = blocked || working.has(`${id} ${activeBeingId}`);  // a refresh comes in the middle of it
    }
    const busy = blocked || sending.has(activeBeingId);
    $("chat-input").disabled = $("btn-attach-image").disabled = busy;
    $("btn-send").disabled = busy || pendingImages.some(img => !img.data_b64);
    $("attach-preview").inert = busy;
    const actions = document.querySelector("#panel-activity .activity-grid");
    if (actions) actions.inert = blocked;
    if (blocked && $("model-dialog").open) $("model-dialog").close();
  }

  async function loadBeing(id = requestedBeingId) {
    const version = ++viewVersion;
    requestedBeingId = id;
    updateResidentControls();
    try {
      const key = encodeURIComponent(id);
      const [next, activity] = await Promise.all([
        api(`/api/beings/${key}`),
        api(`/api/activity?being=${key}`).catch(() => null),
      ]);
      if (version !== viewVersion) return;
      if (next.being?.id !== id) throw new Error("Unexpected letter recipient");
      if (id !== activeBeingId) {
        const input = $("chat-input");
        drafts.set(activeBeingId, { text: input.value, images: pendingImages });
        const draft = drafts.get(id);
        drafts.delete(id);
        input.value = draft?.text ?? unsentDraft(id, next.messages);
        pendingImages = draft?.images || [];
        renderAttachPreview();
        autoSizeTextarea(input);
        updateSlashMenu();
      } else if (!overview) {
        $("chat-input").value = unsentDraft(id, next.messages);
        autoSizeTextarea($("chat-input"));
      }
      // The home sends only the newest letters. Those that are on the page already stay there.
      const letters = id === activeBeingId ? overview?.messages || [] : [];
      const known = letters.findIndex((m) => m.id === next.messages?.[0]?.id);
      if (known > 0) next.messages.unshift(...letters.slice(0, known));
      activeBeingId = id;
      sessionStorage.setItem("anima_shown", id);
      overview = next;
      activityData = activity?.being_id === id ? activity : null;
      renderAll();
    } catch (err) {
      if (version !== viewVersion) return;
      requestedBeingId = activeBeingId;
      throw err;
    } finally {
      if (version === viewVersion) updateResidentControls();
    }
  }

  /* ---- Model Switcher ---- */
  function currentRoleModel() {
    const b = overview?.being;
    if (activeModelRole === "background") return b?.background_model || "";
    if (activeModelRole === "fallback") return b?.fallback_model || "";
    return b?.model || homeState?.default_model || "";
  }

  function renderCircuitSummary() {
    const b = overview?.being;
    const primary = `${b?.model || homeState?.default_model || "—"}${overview?.model_away ? ` (${t("model_away")} ${localTime(overview.model_away_since)}: ${overview.model_away})` : ""}`;
    const bg = b?.background_model || t("role_same");
    const fb = b?.fallback_model || t("role_none");
    $("model-circuit-summary").textContent = `${t("role_primary")}: ${primary}\n${t("role_background")}: ${bg}\n${t("role_fallback")}: ${fb}`;
    $("btn-clear-role").hidden = activeModelRole === "primary";
    $("background-hint").hidden = activeModelRole !== "background";
    document.querySelectorAll("#model-role-switch .role-btn").forEach((btn) => {
      choose(btn, btn.dataset.role === activeModelRole);
    });
  }

  let chatgptRevokeWarning = "";

  let chatgptPoll, chatgptVersion = 0;
  function clearRedirect() {
    $("chatgpt-redirect").value = "";
    $("chatgpt-answer").textContent = "";
    $("chatgpt-remote").open = false;
  }

  function renderChatGPTBanner(status) {
    const st = status || homeState?.chatgpt || { connected: false };
    const textEl = $("chatgpt-status-text");
    const btnConn = $("btn-chatgpt-connect");
    const btnDisc = $("btn-chatgpt-disconnect");
    const warn = st.last_revoke_warning || "";
    const waiting = st.pending?.state === "waiting" && !st.connected;
    const badge = $("service-status");
    if (badge?.dataset.forService === "chatgpt") badge.textContent = st.connected ? tr("Signed in", "Вхід виконано") :
      waiting ? tr("Waiting", "Очікую") : "";
    $("chatgpt-remote").hidden = !waiting;
    btnConn.textContent = waiting ? tr("Start over", "Почати заново") : t("connect");
    if (!waiting) clearRedirect();
    if (waiting) {
      textEl.textContent = t("chatgpt_waiting") + " ";
      const url = String(st.pending.url || "");
      if (url.startsWith("https://")) textEl.append(el("a", { href: url, target: "_blank", rel: "noopener noreferrer", text: t("chatgpt_open") }));
      btnConn.hidden = false;
      btnDisc.hidden = true;
      if (!chatgptPoll) watchChatGPT();
    } else if (st.connected) {
      chatgptRevokeWarning = "";
      textEl.textContent = `${t("chatgpt_connected")}${st.email ? ` (${st.email})` : ""}${warn ? ` · ⚠ ${warn}` : ""}`;
      btnConn.hidden = true;
      btnDisc.hidden = false;
    } else if (chatgptRevokeWarning) {
      textEl.textContent = chatgptRevokeWarning;
      btnConn.hidden = false;
      btnDisc.hidden = true;
    } else if (st.pending && st.pending.state === "cancelled" && st.pending.revoked === false && st.pending.error) {
      textEl.textContent = `⚠ ${st.pending.error}`;
      btnConn.hidden = false;
      btnDisc.hidden = true;
    } else if (warn) {
      textEl.textContent = `⚠ ${warn}`;
      btnConn.hidden = false;
      btnDisc.hidden = true;
    } else if (st.signed_in && !st.plan_usage_enabled) {
      textEl.textContent = `${t("chatgpt_plan_disabled")}${st.email ? ` (${st.email})` : ""}`;
      btnConn.hidden = false;
      btnDisc.hidden = true;
    } else if (st.pending && st.pending.state === "error") {
      textEl.textContent = `⚠ ${st.pending.error}`;
      btnConn.hidden = false;
      btnDisc.hidden = true;
    } else {
      textEl.textContent = t("chatgpt_idle");
      btnConn.hidden = false;
      btnDisc.hidden = true;
    }
  }

  async function loadModelsDialog() {
    if (!$("model-dialog").open || modelTarget !== activeBeingId) return;
    const version = ++catalogVersion;
    renderCircuitSummary();
    $("custom-model-input").value = currentRoleModel();
    const localBox = $("local-models-list");
    const cloudBox = $("cloud-models-list");
    localBox.replaceChildren(el("p", { class: "muted", text: "…" }));
    cloudBox.replaceChildren();

    const catalog = await api("/api/models");
    if (version !== catalogVersion || !$("model-dialog").open || modelTarget !== activeBeingId) return;
    renderChatGPTBanner(catalog.chatgpt);
    const current = currentRoleModel();

    localBox.replaceChildren();
    for (const req of (catalog.auth_required || [])) {
      localBox.appendChild(el("p", { class: "muted", text: `⚠ ${req.hint}` }));
    }
    if (!catalog.local?.length && !(catalog.auth_required || []).length) {
      localBox.appendChild(el("p", { class: "muted", text: t("no_local_models") }));
    } else {
      for (const m of catalog.local) {
        const meta = [m.provider, m.loaded === true ? t("model_loaded") : null, m.context_length ? `${t("model_context")} ${m.context_length}` : null]
          .filter(Boolean).join(" · ");
        localBox.appendChild(
          el(
            "button",
            {
              type: "button",
              class: "model-card" + (m.spec === current ? " selected" : ""),
              "data-spec": m.spec,
              onclick: () => applyModel(m.spec),
            },
            el("span", { class: "model-card-title", text: m.model }),
            el("span", { class: "model-card-meta", text: meta }),
          ),
        );
      }
    }

    cloudBox.replaceChildren();
    for (const c of (catalog.cloud || [])) {
      if (c.provider === "opencode_go") {
        if (!c.models?.length) {
          cloudBox.append(el("p", { class: "muted", text: c.status === "unavailable"
            ? tr("OpenCode Go catalog unavailable. Try Refresh.", "Каталог OpenCode Go недоступний. Спробуйте оновити.")
            : tr("No compatible OpenCode Go models.", "Немає сумісних моделей OpenCode Go.") }));
        }
        for (const m of c.models || []) {
          const meta = ["OpenCode Go", m.context_length ? m.context_length.toLocaleString() + " ctx" : "",
            m.supports_images ? tr("Images", "Зображення") : ""].filter(Boolean).join(" · ");
          const specs = Object.values(m.specs);
          const spec = specs.includes(current) ? current : m.spec;
          const card = el("button", { type: "button", class: "model-card" + (spec === current ? " selected" : ""),
            "data-spec": spec, onclick: () => applyModel(card.dataset.spec) },
            el("span", { class: "model-card-title", text: m.name }),
            el("span", { class: "model-card-meta", text: meta }));
          if (!specs.length) {
            cloudBox.append(card);
            continue;
          }
          const select = el("select", { "aria-label": m.name + " · " + tr("Reasoning effort", "Рівень міркування") },
            el("option", { value: m.spec, text: tr("Default effort", "Типовий рівень") }),
            ...Object.entries(m.specs).map(([effort, value]) => el("option", { value, text: effort })));
          select.value = spec;
          select.addEventListener("change", () => {
            card.dataset.spec = select.value;
            card.classList.toggle("selected", select.value === currentRoleModel());
          });
          cloudBox.append(el("div", { class: "model-variant" }, card, select));
        }
        continue;
      }
      const [ready, missing] = c.provider === "chatgpt" ? ["chatgpt_connected", "chatgpt_needed"] : ["key_set", "key_needed"];
      for (const spec of c.examples) {
        cloudBox.appendChild(
          el(
            "button",
            {
              type: "button",
              class: "model-card" + (spec === current ? " selected" : ""),
              "data-spec": spec,
              onclick: () => applyModel(spec),
            },
            el("span", { class: "model-card-title", text: spec }),
            el("span", { class: "model-card-meta", text: t(c.configured ? ready : missing) }),
          ),
        );
      }
    }
  }

  async function applyModel(spec) {
    const target = modelTarget;
    if (!$("model-dialog").open || target !== activeBeingId || target !== requestedBeingId) return;
    const version = catalogVersion;
    const applyAll = $("apply-all-beings").checked;
    try {
      const res = await api("/api/model", {
        method: "POST",
        body: JSON.stringify({ model: spec, role: activeModelRole, being_id: target, apply_all: applyAll }),
      });
      showToast(`${t("model_switched")}[${res.role}] ${res.model || t("role_cleared")}${res.problem ? `. ${res.problem}` : ""}`);
      await loadState();
      if (version !== catalogVersion || !$("model-dialog").open || target !== modelTarget) return;
      renderCircuitSummary();
      $("custom-model-input").value = currentRoleModel();
      for (const card of document.querySelectorAll(".model-card")) card.classList.toggle("selected", card.dataset.spec === currentRoleModel());
    } catch (err) {
      showToast(err.message);
    }
  }


  /* ---- Connections: one set of form controls, shared with the older panes ---- */
  const tr = (en, uk) => lang === "uk" ? uk : en;
  const removedCredentials = new Set();
  const resetAddresses = new Set();
  let lastMailAddress = "";
  // Only warn for a draft that was explicitly checked and has not passed.
  const unverifiedDrafts = new Set();
  const extraSecrets = {
    "set-email-password": "email_app_password", "key-google_tts": "google_tts_api_key",
    "key-google_tts_2": "google_tts_api_key_2", "key-google_tts_3": "google_tts_api_key_3",
    "key-computer": "computer_use_token", "key-browser": "browser_bridge_token",
  };
  const extraText = {
    "set-email-username": "email_username", "set-browser-url": "browser_bridge_url",
    "set-computer-url": "computer_use_remote_url", "set-searxng-url": "searxng_url",
  };
  const localModels = ["lmstudio", "llamacpp", "ollama"];
  let connectionInfo, connectionVersion = 0;
  const movedFields = [];
  function initConnectionFields(hs) {
    removedCredentials.clear();
    resetAddresses.clear();
    lastMailAddress = $("set-email-address").value.trim();
    unverifiedDrafts.clear();
    $("connection-search").value = "";
    onlyConnected = false;
    $("connection-fields").replaceChildren();
    function field(id, label, type, value = "") {
      const input = el("input", { id, type, autocomplete: "off", spellcheck: "false" });
      input.value = value;
      $("connection-fields").append(el("div", {}, el("label", { class: "field-label", for: id, text: label }), input));
    }
    for (const [id, key] of Object.entries(extraText)) {
      if (key === "email_username") $(id).value = hs[key] || "";
      else field(id, tr("Server URL", "Адреса сервера"), "text", hs[key] || "");
    }
    for (const model of localModels) {
      field(`set-${model}-url`, tr("Server URL", "Адреса сервера"), "text", hs.provider_urls?.[model] || "");
      if (model !== "ollama") field("key-" + model, tr("API key (optional)", "API-ключ (необов’язково)"), "password");
    }
    for (const id of Object.keys(extraSecrets)) {
      if (id.startsWith("key-")) field(id, id.includes("tts") ? tr("API key", "API-ключ") : tr("Access token", "Токен доступу"), "password");
    }
    for (const [protocol, usual] of [["imap", 993], ["smtp", 587]]) {
      const box = $("set-email-" + protocol);
      const port = hs[`email_${protocol}_port`];
      if (box.value && port && port !== usual && !/:\d+$/.test(box.value)) box.value += ":" + port;
    }
  }

  function addConnectionChanges(payload) {
    for (const [id, key] of Object.entries(extraText)) payload[key] = $(id).value.trim();
    for (const [id, key] of Object.entries(extraSecrets)) {
      if ($(id).value.trim()) payload[key] = $(id).value.trim();
    }
    for (const name of localModels) {
      payload.provider_urls[name] = $(`set-${name}-url`).value.trim();
      const key = $("key-" + name)?.value.trim();
      if (key) payload.api_keys[name] = key;
    }
    if (removedCredentials.size) payload.remove_credentials = Array.from(removedCredentials);
  }

  // Descriptions are searchable in either language, including common provider names.
  const catalogPost = (action, data) => api("/api/connections/catalog/" + action, {
    method: "POST", body: JSON.stringify(data),
  });
  const authLabel = method => ({
    auto: tr("Automatic · sign in if needed", "Автоматично · вхід за потреби"),
    public: tr("No sign-in", "Без входу"), google: tr("Google · Read only", "Google · Лише читання"),
    oauth: tr("Sign in with the service", "Вхід через сервіс"), key: tr("API key", "API-ключ"),
    bearer: tr("Access token", "Токен доступу"),
  })[method];
  function catalogGroups() {
    const linked = connectionInfo?.connected || [];
    const presets = connectionInfo?.catalog || [];
    const items = presets.filter(s => !linked.some(entry => entry.url === s.url && entry.service !== s.id)).map(s => ({
      ...s, catalog: true, noKey: true, link: linked.find(entry => entry.service === s.id && entry.url === s.url),
      sub: linked.some(entry => entry.url === s.url && !entry.method) ? tr("Verify permissions", "Перевір дозволи") :
        ["github-tools", "linear", "neon"].includes(s.id) ?
          authLabel(s.auth) + tr(" · Read only", " · Лише читання") : authLabel(s.auth),
      aliases: s.url + " " + ({
        "google-gmail": "пошта mail", "google-drive": "диск файли", "google-sheets": "таблиці",
        "google-calendar": "календар зустрічі", "google-tasks": "задачі завдання",
        "google-docs": "документи", "google-contacts": "контакти", "google-slides": "презентації",
        "google-chat": "чат", notion: "нотатки ноушн", atlassian: "джира", linear: "issues задачі",
      }[s.id] || ""),
    }));
    const googleItems = items.filter(s => s.auth === "google");
    const googleGroup = googleItems.length > 1 ? [{
      id: "google-workspace",
      name: "Google Workspace",
      catalog: true,
      noKey: true,
      googleBundle: true,
      auth: "google",
      googleServices: googleItems,
      sub: (() => {
        const active = googleItems.filter(s => s.link);
        if (active.length) {
          const names = active.map(s => s.name.replace(/^Google /, "")).slice(0, 4).join(", ");
          const extra = active.length > 4 ? ` +${active.length - 4}` : "";
          return names + extra + tr(" · Read only", " · Лише читання");
        }
        return "Gmail · Calendar · Drive · Docs · Sheets · Tasks…";
      })(),
      aliases: googleItems.map(s => [s.id, s.name, s.url, s.aliases].join(" ")).join(" "),
    }] : googleItems;
    return [
      [tr("Your MCP services", "Власні сервіси MCP"), linked.filter(s => !items.some(i => i.link === s)).map(s => ({
        id: "linked-" + s.id, name: s.name, catalog: true, noKey: true, link: s, url: s.url,
        sub: [s.service === "legacy" ? tr("MCP settings", "Налаштування MCP") :
          tr("Custom access", "Власні дозволи"), s.url].join(" · "),
        aliases: presets.find(p => p.url === s.url)?.name,
      }))],
      [tr("Work & projects", "Робота й проєкти"), items.filter(s => s.auth === "oauth")],
      ["Google Workspace", googleGroup],
      [tr("Development & payments", "Розробка й платежі"), items.filter(s => ["key", "bearer"].includes(s.auth))],
      [tr("Web & documentation", "Веб і документація"), items.filter(s => s.auth === "public")],
    ];
  }

  let onlyConnected = false;
  function catalogBar() {
    const bar = $("catalog-bar"), results = $("registry-results");
    bar.replaceChildren();
    results.replaceChildren();
    if (!connectionInfo?.catalog) return;
    const query = $("connection-search").value.trim();
    const filter = action(tr("Connected", "Підключені"), () => {
      onlyConnected = !onlyConnected;
      showDirectory();
      $("catalog-filter").focus();
    });
    filter.id = "catalog-filter";
    choose(filter, onlyConnected);
    const custom = (item = {}) => showService({
      id: "custom", name: tr("Add by URL", "Додати за адресою"), ...item, noKey: true, catalog: true,
      link: connectionInfo.connected?.find(s => s.url === item.url),
    });
    const add = action(tr("+ URL", "+ За URL"), () => custom());
    add.id = "catalog-add";
    const search = action(query ? tr("Search MCP ↗", "Шукати в MCP ↗") : tr("MCP Registry ↗", "Реєстр MCP ↗"), () => {
      results.replaceChildren();
      lookup();
    });
    search.title = query ? tr("Send the search term to the public MCP Registry", "Надіслати запит у відкритий реєстр MCP") :
      tr("Browse the public MCP Registry", "Відкрити каталог з публічного реєстру MCP");
    search.id = "catalog-search";
    bar.append(filter, add, search);
    async function lookup(cursor = "") {
      const version = connectionVersion;
      search.disabled = true;
      const loading = note(tr("Searching the public MCP Registry…", "Шукаю у відкритому реєстрі MCP…"));
      results.append(loading);
      try {
        const response = await catalogPost("search", { query, cursor });
        if (version !== connectionVersion || $("connection-directory").hidden) return;
        loading.remove();
        if (!cursor) results.append(note(tr("Community listings. Verify the publisher and address before connecting.",
          "Записи спільноти. Перевір видавця й адресу перед підключенням.")),
          action(tr("Close results", "Закрити результати"), () => showDirectory()));
        const group = el("div", { class: "connection-group" });
        for (const item of response.items) {
          group.append(el("button", { type: "button", class: "connection-row",
            onclick: () => {
              const preset = catalogGroups().flatMap(([, services]) => services)
                .find(s => s.url === item.url || s.googleServices?.some(g => g.url === item.url));
              if (preset) showService(preset);
              else custom(item);
            } },
            el("span", { class: "connection-label", dir: "ltr" }, el("span", { text: item.name }),
              el("span", { class: "muted", text: item.publisher }), el("span", { text: item.url })),
            el("span", { class: "connection-arrow", text: "›" })));
        }
        if (group.childElementCount) results.append(group);
        else results.append(note(tr("No compatible HTTPS services on this page.", "На цій сторінці немає сумісних HTTPS-сервісів.")));
        if (response.cursor && response.cursor !== cursor) {
          const more = action(tr("More results", "Ще результати"), () => { more.remove(); lookup(response.cursor); });
          results.append(more);
        }
      } catch (_) {
        loading.textContent = tr("Registry unavailable. Try again or enter a service URL.",
          "Реєстр недоступний. Спробуй ще раз або введи адресу сервісу.");
        if (cursor && version === connectionVersion) results.append(action(tr("Retry", "Повторити"), e => { e.currentTarget.remove(); loading.remove(); lookup(cursor); }));
      } finally { search.disabled = false; }
    }
  }

  function connectionGroups() {
    const api = tr("API key", "API-ключ"), token = tr("Access token", "Токен доступу");
    const local = tr("Server URL and optional key", "Адреса сервера й необов’язковий ключ");
    const login = tr("Install and sign in", "Встановлення та вхід");
    const tts = (id, name) => ({ id, name, sub: tr("Voice synthesis", "Озвучення тексту"), url: "https://console.cloud.google.com/apis/credentials" });
    return [
      [tr("Mail & messages", "Пошта й повідомлення"), [
        { id: "email", name: tr("Email", "Електронна пошта"), sub: "Gmail · iCloud · Yahoo · IMAP / SMTP", secret: "set-email-password" },
        { id: "telegram", name: "Telegram", sub: "BotFather", secret: "set-tg-token", url: "https://t.me/BotFather", aliases: "телеграм" },
        { id: "calendar", name: tr("Calendar", "Календар"), sub: "Google Calendar · iCal · ICS", noKey: true },
      ]],
      ...catalogGroups(),
      [tr("AI models", "Моделі ШІ"), [
        { id: "anthropic", name: "Claude", sub: "Anthropic · " + api, url: "https://console.anthropic.com/settings/keys", aliases: "клод клауд" },
        { id: "gemini", name: "Gemini", sub: "Google AI Studio · " + api, url: "https://aistudio.google.com/apikey", aliases: "джемінай джеміні" },
        { id: "chatgpt", name: "ChatGPT", sub: tr("Sign in with a subscription", "Вхід за підпискою"), noKey: true, aliases: "openai codex чатгпт" },
        { id: "openai", name: "OpenAI", sub: "GPT · " + api, url: "https://platform.openai.com/api-keys" },
        { id: "openrouter", name: "OpenRouter", sub: "DeepSeek · " + api, url: "https://openrouter.ai/settings/keys" },
        { id: "opencode_go", name: "OpenCode Go", sub: tr("Subscription", "Підписка") + " · " + api, url: "https://opencode.ai/console" },
      ]],
      [tr("Search & tools", "Пошук та інструменти"), [
        { id: "github", name: "GitHub", sub: token, secret: "set-github-token", url: "https://github.com/settings/tokens" },
        { id: "tavily", name: "Tavily", sub: tr("Web search", "Пошук в інтернеті"), secret: "set-tavily", url: "https://app.tavily.com/" },
        { id: "searxng", name: "SearXNG", sub: tr("Search server", "Пошуковий сервер"), noKey: true },
        { id: "typesafe", name: "TypeSafe", sub: "Jev · Animals API", secret: "set-typesafe" },
        { id: "mcp", name: "MCP", sub: tr("External tools", "Зовнішні інструменти"), section: "mcp", noKey: true },
      ]],
      [tr("Voice", "Голос"), [
        { id: "groq", name: "Groq", sub: tr("Speech recognition", "Розпізнавання мовлення"), secret: "set-groq", url: "https://console.groq.com/keys" },
        tts("google_tts", "Google Cloud TTS"), tts("google_tts_2", "Google Cloud TTS · 2"), tts("google_tts_3", "Google Cloud TTS · 3"),
      ]],
      [tr("Background agents", "Фонові агенти"), [
        { id: "claude", name: "Claude Code", command: "claude", aliases: "клод" },
        { id: "codex", name: "Codex", command: "codex login --device-auth", aliases: "openai chatgpt" },
        { id: "agy", name: "Antigravity", command: "agy login --no-browser", aliases: "google gemini антигравіті" },
        { id: "qwen", name: "Qwen Code", command: "qwen" },
        { id: "opencode", name: "OpenCode", command: "opencode auth login" },
      ].map(item => ({ ...item, noKey: true, sub: login + " · CLI" }))],
      [tr("Local models", "Локальні моделі"), [
        { id: "ollama", name: "Ollama", sub: tr("Server URL", "Адреса сервера"), noKey: true },
        ...[["lmstudio", "LM Studio"], ["llamacpp", "llama.cpp"], ["splash", "Splash"], ["unsloth", "Unsloth"]]
          .map(([id, name]) => ({ id, name, sub: local })),
      ]],
      [tr("Devices & homes", "Пристрої й доми"), [
        { id: "browser", name: tr("Browser bridge", "Віддалений браузер"), sub: token },
        { id: "computer", name: tr("Computer use", "Керування комп’ютером"), sub: token },
        { id: "federation", name: tr("Federation", "Федерація"), sub: tr("Shared token", "Спільний токен"), secret: "set-fed-token" },
      ]],
    ];
  }
  const secretId = service => service.noKey ? null : service.secret || "key-" + service.id;
  const action = (text, onclick, style = "ghost") => el("button", { type: "button", class: "btn small " + style, text, onclick });
  const note = text => el("div", { class: "muted", text });
  const linkOut = (url, text) => el("a", { href: url, text: text + " ↗", target: "_blank", rel: "noopener noreferrer" });
  const cliList = () => $("set-cli-agents").value.toLowerCase().split(/[\s,]+/).filter(Boolean);

  function connectionStatus(service) {
    const id = service.id;
    if (service.googleBundle) {
      const linked = (service.googleServices || []).filter(s => s.link);
      if (!linked.length) return "";
      if (linked.some(s => s.link.needs_login)) return tr("Sign in again", "Увійди знову");
      if (linked.some(s => s.link.trouble)) return tr("Check access", "Перевір доступ");
      if (linked.every(s => !s.link.enabled)) return tr("Off", "Вимкнено");
      return tr("Connected", "Підключено") + " · " + linked.length;
    }
    if (service.catalog) return !service.link ? "" : !service.link.enabled ? tr("Off", "Вимкнено") :
      service.link.needs_login ? tr("Sign in again", "Увійди знову") : service.link.trouble ? tr("Check access", "Перевір доступ") : tr("Connected", "Підключено");
    if (removedCredentials.has(id)) return tr("Will remove", "До видалення");
    if (secretId(service) && $(secretId(service)).value.trim()) return tr("Unsaved", "Не збережено");
    if (connectionInfo.sources[id] === "saved") return tr("Saved", "Збережено");
    if (connectionInfo.sources[id] === "external") return tr("External", "Задано окремо");
    if (id === "chatgpt" && homeState?.chatgpt?.connected) return tr("Signed in", "Вхід виконано");
    if (service.command) {
      const agent = connectionInfo.agents[id] || {};
      if (!agent.installed) return tr("Not installed", "Не встановлено");
      if (agent.mode === "off" || agent.checked === false) return tr("Sign in", "Увійти");
      if (agent.checked) return tr("Signed in", "Вхід виконано");
      if (agent.mode === "key") return tr("Key saved", "Ключ збережено");
      if (agent.shared_login && agent.mac_keychain) return tr("Mac session", "Сесія Mac");
      if (["native", "terminal"].includes(agent.mode)) return tr("Local profile", "Локальний профіль");
      return tr("Installed", "Встановлено");
    }
    if (id === "mcp") return String(homeState.mcp_servers?.length || 0);
    if (id === "calendar" && ["urls", "paths", "cli"].some(k => $("set-cal-" + k).value.trim())) return t("tag_configured");
    return "";
  }

  function showDirectory(keepResults = false) {
    restoreConnectionFields();
    $("connection-directory").hidden = false;
    const list = $("connection-list");
    list.replaceChildren();
    if (!keepResults || $("catalog-search")?.disabled) catalogBar();
    if (!connectionInfo) return;
    const filter = $("connection-search").value.trim().toLowerCase();
    for (const [title, services] of connectionGroups()) {
      const group = el("div", { class: "connection-group" });
      for (const s of services) {
        if (![title, s.id, s.name, s.sub, s.aliases].join(" ").toLowerCase().includes(filter)) continue;
        const status = connectionStatus(s);
        const hasBundleLink = s.googleBundle && s.googleServices.some(g => g.link);
        if (onlyConnected && !s.link && !hasBundleLink && !["external", "saved"].includes(connectionInfo.sources[s.id]) &&
            !(s.id === "chatgpt" && homeState?.chatgpt?.connected) &&
            !(s.id === "calendar" && status) && !(s.command && connectionInfo.agents[s.id]?.installed &&
              connectionInfo.agents[s.id].checked !== false &&
              (connectionInfo.agents[s.id].checked || ["native", "key", "terminal"].includes(connectionInfo.agents[s.id].mode) ||
               (connectionInfo.agents[s.id].mode !== "off" && cliList().includes(s.id))))) continue;
        group.append(el("button", { type: "button", class: "connection-row", "data-service": s.id,
          onclick: () => s.section ? setSettingsSection(s.section) : showService(s) },
          el("span", { class: "connection-mark", "aria-hidden": "true", text: s.command ? ">_" : s.id === "email" ? "@" : s.name[0] }),
          el("span", { class: "connection-label" }, el("span", { text: s.name }), el("span", { class: "muted", text: s.sub })),
          status ? el("span", { class: "connection-status", text: status }) : null,
          el("span", { class: "connection-arrow", "aria-hidden": "true", text: "›" })));
      }
      if (group.childElementCount) list.append(el("div", { class: "settings-group-title", text: title }), group);
    }
    if (!list.childElementCount) list.append(note(tr("No matches. Try another name.", "Нічого не знайдено. Спробуй іншу назву.")));
  }

  async function loadConnections() {
    connectionInfo = null;
    showDirectory();
    const version = connectionVersion;
    const list = $("connection-list");
    list.append(note(tr("Loading…", "Завантажую…")));
    try {
      const info = await api("/api/connections");
      if (version !== connectionVersion) return;
      if (!info.sources || !info.agents || !info.checks) throw Error();
      connectionInfo = info;
      showDirectory();
    } catch (_) {
      if (version === connectionVersion) list.replaceChildren(note(t("no_connection")), action(tr("Retry", "Повторити"), loadConnections));
    }
  }

  function restoreConnectionFields() {
    connectionVersion++;
    if ($("connection-detail").contains($("chatgpt-banner"))) clearRedirect();
    $("service-fields")?.cleanup?.();
    for (const [marker, node] of movedFields.splice(0)) marker.replaceWith(node);
    $("connection-detail").replaceChildren();
    $("connection-detail").hidden = true;
  }
  function borrow(node) {
    const marker = document.createComment("settings field");
    node.before(marker);
    movedFields.push([marker, node]);
    return node;
  }
  const formField = id => borrow($(id).parentElement);
  $("settings-form").addEventListener("input", e => {
    const url = /^set-(.+)-url$/.exec(e.target.id);
    if (url && e.target.value.trim() && resetAddresses.delete(url[1])) $("reset-address")?.refresh?.();
    if (e.target.type !== "password") return;
    for (const [, services] of connectionGroups()) {
      const field = services.find(s => secretId(s) === e.target.id);
      if (field) {
        if (e.target.value.trim()) removedCredentials.delete(field.id);
        unverifiedDrafts.delete(field.id);
        break;
      }
    }
  }, true);
  $("manage-connections").addEventListener("click", () => setSettingsSection("connections"));
  $("connection-search").addEventListener("input", () => { if (connectionInfo) showDirectory(); });
  $("connection-search").addEventListener("keydown", e => {
    if (e.key === "Enter") {
      e.preventDefault();
      $("connection-list").querySelector("button")?.click();
    }
  });
  $("settings-dialog").addEventListener("close", () => {
    restoreConnectionFields();
    for (const secret of document.querySelectorAll("#settings-form input[type=password]")) secret.value = "";
    removedCredentials.clear();
  });


  const mailPresets = {
    Gmail: ["imap.gmail.com:993", "smtp.gmail.com:587", "https://myaccount.google.com/apppasswords"],
    iCloud: ["imap.mail.me.com:993", "smtp.mail.me.com:587", "https://account.apple.com/"],
    Yahoo: ["imap.mail.yahoo.com:993", "smtp.mail.yahoo.com:465", "https://login.yahoo.com/account/security"],
  };
  function presetForHosts() {
    return Object.keys(mailPresets).find(name => {
      const [imap, smtp] = mailPresets[name];
      const outgoing = $("set-email-smtp").value.trim();
      return [imap, imap.split(":")[0]].includes($("set-email-imap").value.trim()) &&
        (smtp === outgoing || smtp === outgoing + ":587");
    }) || "";
  }
  function forgetMailLogin() {
    const username = $("set-email-username"), password = $("set-email-password");
    if (username.value || password.value) showToast(tr("Mailbox changed. Check the login and enter the app password again.",
      "Скринька змінилася. Перевір логін і введи пароль застосунку ще раз."));
    username.value = password.value = "";
    unverifiedDrafts.delete("email");
  }
  // This field also lives in Integrations when the service card is closed.
  $("set-email-address").addEventListener("change", e => {
    const address = e.target.value.trim();
    if (address === lastMailAddress) return;
    if (lastMailAddress) forgetMailLogin();
    lastMailAddress = address;
    const inbox = $("set-email-imap"), out = $("set-email-smtp");
    if (presetForHosts() || (!inbox.value && !out.value)) {
      const domain = address.split("@")[1]?.toLowerCase();
      const name = { "gmail.com": "Gmail", "googlemail.com": "Gmail", "icloud.com": "iCloud", "me.com": "iCloud", "yahoo.com": "Yahoo" }[domain];
      [inbox.value, out.value] = mailPresets[name] || ["", ""];
    }
    inbox.dispatchEvent(new Event("input", { bubbles: true }));
  });

  function completeMailEdit(data) {
    if (settingsHome.email_revision) data.email_revision = settingsHome.email_revision;
    for (const [protocol, usual] of [["imap", 993], ["smtp", 587]]) {
      const host = "email_" + protocol + "_host", port = "email_" + protocol + "_port";
      if (host in data && data[host] !== settingsShown[host] && !/:\d+$/.test(data[host]) &&
          settingsHome[port] && settingsHome[port] !== usual) data[port] = usual;
    }
  }

  function emailFields(box) {
    const address = $("set-email-address"), inbox = $("set-email-imap"), out = $("set-email-smtp");
    const preset = el("select", { id: "email-preset" },
      el("option", { value: "", text: tr("Custom servers", "Власні сервери") }),
      ...Object.keys(mailPresets).map(name => el("option", { value: name, text: name })));
    const help = note("");
    function showHelp() {
      const row = mailPresets[preset.value];
      help.replaceChildren(row ? linkOut(row[2], tr("Create an app password", "Створити пароль застосунку")) :
        tr("Use an app password from your email provider.", "Використай пароль застосунку від свого поштового сервісу."));
    }
    function detect() {
      preset.value = presetForHosts();
      showHelp();
    }
    detect();
    preset.onchange = () => {
      if (preset.value !== presetForHosts()) forgetMailLogin();
      [inbox.value, out.value] = mailPresets[preset.value] || ["", ""];
      inbox.dispatchEvent(new Event("input", { bubbles: true }));
    };
    const hasMaildir = Boolean($("set-email-maildir").value);
    const advanced = el("details", { class: "connection-advanced" }, el("summary", { text: tr("Mail servers and login", "Поштові сервери й логін") }),
      el("div", { class: "two-col mt-md" }, formField("set-email-imap"), formField("set-email-smtp"), formField("set-email-username"), formField("set-email-maildir")));
    const onAddress = () => {
      detect();
      advanced.open = Boolean(hasMaildir || $("set-email-username").value || (!preset.value && (address.value || inbox.value || out.value)));
    };
    const mailEvents = new AbortController();
    const options = { signal: mailEvents.signal };
    address.addEventListener("change", onAddress, options);
    inbox.addEventListener("input", detect, options);
    out.addEventListener("input", detect, options);
    preset.addEventListener("change", () => { advanced.open = hasMaildir || !preset.value; }, options);
    box.cleanup = () => mailEvents.abort();
    box.append(el("div", { class: "two-col" }, formField(address.id),
        el("div", {}, el("label", { class: "field-label", for: preset.id, text: tr("Provider", "Поштовий сервіс") }), preset)),
      formField("set-email-password"), help, advanced,
      note(tr("IMAP checks inbox access. SMTP is optional. No messages will be sent.", "IMAP перевіряє доступ до скриньки. SMTP необов’язковий. Перевірка не надсилає листів.")));
    onAddress();
    if (hasMaildir) box.append(note(tr("Local Maildir takes priority over IMAP until you clear its path.", "Аніма читає локальну Maildir замість IMAP, доки вказано шлях до неї.")));
  }

  function agentFields(box, service) {
    const { id } = service, agent = connectionInfo.agents[id] || {};
    const allowed = el("input", { type: "checkbox", id: "agent-allowed" });
    allowed.checked = cliList().includes(id);
    allowed.disabled = !allowed.checked && id === "opencode" && !agent.full;
    allowed.onchange = () => {
      const names = cliList().filter(name => name !== id);
      if (allowed.checked) names.push(id);
      $("set-cli-agents").value = names.join(", ");
      if (!allowed.checked && id === "opencode" && !agent.full) allowed.disabled = true;
    };
    const setup = el("div", { class: "agent-setup" });
    const status = el("div", { class: "connection-result", role: "status", "aria-live": "polite" });
    const browser = el("div", { class: "agent-prompt" });
    const cancel = action(tr("Cancel", "Скасувати"), () => {
      cancelling = true;
      browser.replaceChildren();
      cancel.disabled = true;
      if (ticket) send("cancel", { ticket }).catch(() => {});
    });
    let disposed = false, ticket = "", busy = false, cancelling = false, promptUrl = "", timer;
    let keyDraft = null;
    const apiPath = "/api/connections/agents";
    function send(operation, fields = {}) {
      return api(apiPath, { method: "POST", headers: { "Content-Type": "application/json", "X-Anima-Setup": "1" },
        body: JSON.stringify({ name: id, action: operation, ...fields }) });
    }
    function clear() {
      for (const field of box.querySelectorAll('input[type="password"]')) field.value = "";
      browser.replaceChildren();
      promptUrl = "";
    }
    box.cleanup = () => {
      disposed = true;
      clearTimeout(timer);
      clear();
      if (ticket && busy) send("cancel", { ticket }).catch(() => {});
    };
    function message(reason) {
      return ({
        installed: tr("Installed. You can sign in now.", "Встановлено. Тепер можна увійти."),
        verified: tr("Sign-in verified.", "Вхід перевірено."),
        signed_out: tr("Sign in to continue.", "Увійди, щоб продовжити."),
        host: tr("Using the host account.", "Використовується профіль компʼютера."),
        off: tr("Disconnected from this home.", "Від’єднано від цього дому."),
        cleanup_pending: tr("A previous profile remains on disk. Check permissions and retry removal.",
          "Попередній профіль залишився на диску. Перевір права доступу й повтори видалення."),
        cleaned: tr("Previous profile removed.", "Попередній профіль видалено."),
        changed: tr("The account changed during sign-in. Kept the newer profile.",
          "Під час входу обліковий запис змінився. Залишено новіший профіль."),
        active_task: tr("Wait for this agent to finish its task.", "Дочекайся, поки агент завершить завдання."),
        busy: tr("Setup is in progress. Try again shortly.", "Налаштування триває. Спробуй ще раз за мить."),
        expired: tr("This sign-in expired. Start again.", "Час входу сплив. Почни ще раз."),
        cancelled: tr("Cancelled.", "Скасовано."),
        local_only: tr("Open Anima through localhost or a private SSH tunnel.", "Відкрий Аніму через localhost або приватний SSH-тунель."),
        install_failed: tr("Installation failed. Check the network and platform, or install manually.", "Встановлення не вдалося. Перевір мережу та платформу або встанови вручну."),
        npm: tr("Install Node.js and npm for the account running Anima.", "Встанови Node.js і npm для користувача, від якого працює Аніма."),
        tools: tr("The Google installer needs bash and curl.", "Для встановлення від Google потрібні bash і curl."),
        missing: tr("Install the CLI first.", "Спершу встанови CLI."),
        vault: tr("Check access to Anima’s key storage.", "Перевір доступ до сховища ключів Аніми."),
        keychain: tr("Unlock the login keychain on the Mac running Anima and retry. Do not reset it.",
          "Розблокуй в’язку ключів login на Mac, де працює Аніма, і спробуй знову. Не скидай її."),
        reconnect: tr("Unlock the Mac login keychain and reconnect this account using Switch account.",
          "Розблокуй в’язку ключів login на Mac і підключи акаунт повторно через «Змінити акаунт»."),
        mac_consent: tr("Confirm using this Mac’s Antigravity account.", "Підтвердь використання акаунта Antigravity на цьому Mac."),
        mac_unavailable: tr("Could not verify the Mac session. Check the network and Keychain access, then try again.",
          "Не вдалося перевірити сесію Mac. Перевір мережу та доступ до в’язки ключів і повтори спробу."),
        manual: tr("This version needs interactive sign-in. Use the terminal option below.", "Ця версія потребує інтерактивного входу. Скористайся терміналом нижче."),
        signin_failed: tr("Sign-in failed. Try again or use the terminal.", "Вхід не вдався. Спробуй знову або через термінал."),
        invalid: tr("Check the provider, model and key or code.", "Перевір провайдера, модель і ключ або код."),
      })[reason] || resultMessage(reason);
    }
    function secretField(label, submit) {
      return el("input", { type: "password", autocomplete: "off", placeholder: label, "aria-label": label,
        spellcheck: "false", onkeydown: e => {
          if (e.key === "Enter") { e.preventDefault(); submit(); }
        } });
    }
    function showPrompt(data) {
      if (!data.url || promptUrl === data.url || cancelling) return;
      promptUrl = data.url;
      const link = el("a", { target: "_blank", href: promptUrl, rel: "noreferrer noopener",
        text: tr("Continue with ", "Продовжити через ") + service.name + " ↗" });
      status.textContent = tr("Finish signing in with the provider.", "Заверши вхід на сайті провайдера.");
      browser.replaceChildren(link);
      if (data.device) {
        browser.append(note(tr("Enter this code on the page you opened. Do not share it.", "Введи цей код на відкритій сторінці. Нікому його не передавай.")),
          el("div", { class: "row" }, el("code", { text: data.device }),
            action(tr("Copy code", "Скопіювати код"), () => copyText(data.device).catch(() => {}))));
      } else {
        const submit = async () => {
          if (!input.value.trim() || button.disabled) return;
          button.disabled = true;
          const code = input.value.trim();
          input.value = "";
          try {
            const answer = await send("code", { ticket, code });
            if (disposed || !busy || cancelling) return;
            if (answer.result === "invalid") { button.disabled = false; status.textContent = message("invalid"); return; }
            browser.replaceChildren();
            status.textContent = tr("Checking…", "Перевіряю…");
          } catch (_) { button.disabled = false; }
        };
        const input = secretField(tr("Authorization code", "Код авторизації"), submit);
        const button = action(tr("Confirm", "Підтвердити"), submit);
        browser.append(note(tr("If the provider gives you a code, paste it here.", "Якщо провайдер показав код, встав його сюди.")), input, button);
      }
    }
    async function request(operation, fields = {}) {
      if (busy && operation !== "poll") return;
      if (operation !== "poll") {
        busy = true;
        cancelling = false;
        for (const control of setup.querySelectorAll("button, input, select")) control.disabled = true;
        cancel.hidden = !["install", "repair", "login"].includes(operation);
        cancel.disabled = false;
        status.classList.remove("ok");
        status.textContent = ["install", "repair"].includes(operation) ? tr("Installing…", "Встановлюю…") :
          operation === "login" ? tr("Connecting…", "Підключаю…") : tr("Checking…", "Перевіряю…");
      }
      let data;
      try { data = await send(operation, fields); }
      catch (err) {
        if (ticket) send("cancel", { ticket }).catch(() => {});
        data = { result: err.status === 403 ? "local_only" : "unavailable" };
      }
      if (disposed) {
        if (data.ticket) send("cancel", { ticket: data.ticket }).catch(() => {});
        return;
      }
      if (data.ticket) {
        if (!ticket && cancelling) send("cancel", { ticket: data.ticket }).catch(() => {});
        ticket = data.ticket;
        showPrompt(data);
        timer = setTimeout(() => request("poll", { ticket }), 800);
        return;
      }
      clear();
      ticket = "";
      busy = false;
      cancel.hidden = true;
      if (data.agent) Object.assign(agent, data.agent);
      if (["verified", "off", "host"].includes(data.result)) keyDraft = null;
      if (data.result === "verified") agent.checked = true;
      else if (["off", "host"].includes(data.result)) delete agent.checked;
      else if (["signed_out", "rejected"].includes(data.result) && !keyDraft) agent.checked = false;
      connectionInfo.agents[id] = agent;
      $("service-status").textContent = connectionStatus(service);
      status.textContent = message(data.result || "unavailable");
      status.classList.toggle("ok", ["installed", "verified"].includes(data.result));
      render();
      if (data.result === "manual") {
        const terminal = setup.querySelector("details");
        if (terminal) terminal.open = true;
      }
    }
    function render() {
      setup.replaceChildren();
      if (agent.supported === false) {
        setup.append(note(agent.mode === "error" ? message("vault") : tr("This platform is unsupported.", "Ця платформа не підтримується.")));
        return;
      }
      if (agent.cleanup) setup.append(note(message("cleanup_pending")),
        action(tr("Retry removal", "Повторити видалення"), () => request("cleanup")));
      const managed = ["native", "key", "terminal"].includes(agent.mode);
      const disconnect = action(tr("Disconnect", "Від’єднати"), () => {
        const prompt = agent.mac_keychain
          ? tr("Disconnect from this home? The CLI’s Keychain entry will remain on the Mac.",
            "Від’єднати від цього дому? Запис CLI у в’язці ключів залишиться на Mac.")
          : tr("Remove this home’s local sign-in?", "Видалити локальний вхід цього дому?");
        if (confirm(prompt)) request("disconnect");
      });
      const install = action(agent.private ? tr("Reinstall CLI", "Перевстановити CLI") :
        tr("Install for Anima", "Встановити для Аніми"), () => {
        if (confirm(tr("Install and run this CLI for this home from ", "Встановити й запустити CLI для цього дому з ") +
          agent.package + "?")) request(agent.private ? "repair" : "install");
      }, agent.installed ? "ghost" : "primary");
      if (!agent.installed) {
        setup.append(note(tr("Install the CLI in this home’s private directory.", "Встанови CLI в окремий каталог цього дому.")),
          install, action(tr("Check again", "Перевірити ще раз"), () => request("check")));
        if (managed) setup.append(disconnect);
        return;
      }
      setup.append(note(agent.private ? tr("CLI installed for this home", "CLI встановлено для цього дому") :
        tr("CLI installed on the host", "CLI встановлено на комп’ютері Аніми")));
      if (id === "qwen" || id === "opencode") {
        const options = id === "qwen" ? [["dashscope", "Alibaba Cloud · International"], ["openai", "OpenAI"]] :
          [["openai", "OpenAI"], ["anthropic", "Anthropic"], ["opencode-go", "OpenCode Go"]];
        const provider = el("select", { "aria-label": tr("Provider", "Провайдер") },
          ...options.map(([value, text]) => el("option", { value, text })));
        if (keyDraft || agent.provider) provider.value = keyDraft?.provider || agent.provider;
        const model = el("input", { type: "text", "aria-label": tr("Model ID", "ID моделі"), autocomplete: "off" });
        function defaults() {
          model.value = provider.value === agent.provider ? agent.model :
            ({ dashscope: "qwen3-coder-plus", openai: "gpt-4.1", anthropic: "claude-sonnet-4-6", "opencode-go": "" })[provider.value];
        }
        defaults();
        if (keyDraft) model.value = keyDraft.model;
        const connect = () => {
          if (busy) return;
          if (!key.value.trim() || !model.value.trim()) { status.textContent = message("invalid"); return; }
          keyDraft = { provider: provider.value, model: model.value.trim() };
          const fields = { key: key.value.trim(), ...keyDraft };
          key.value = "";
          request("login", fields);
        };
        const key = secretField(tr("API key", "API-ключ"), connect);
        provider.onchange = () => { defaults(); key.value = ""; };
        model.placeholder = tr("Enter the model ID", "Введи ID моделі");
        model.onkeydown = e => { if (e.key === "Enter") { e.preventDefault(); key.focus(); } };
        setup.append(provider, el("label", {}, tr("Model ID", "ID моделі"), model), key,
          note(tr("Checks the provider key, then saves it encrypted. Model access depends on your plan.",
            "Спочатку перевірю ключ провайдера, потім збережу його зашифрованим. Доступ до моделі залежить від тарифу.")),
          action(managed ? tr("Replace key", "Замінити ключ") : tr("Connect", "Підключити"), connect, "primary"));
      } else if (agent.shared_login) {
        setup.append(note(tr("Antigravity shares the Mac user’s session. To use a separate account, run Anima as another macOS user.",
          "Antigravity використовує спільну сесію користувача Mac. Для окремого акаунта запусти Аніму від іншого користувача macOS.")),
          action(tr("Connect on Mac", "Підключити на Mac"), () => {
            if (confirm(tr("Use the Mac user’s Antigravity account? If signed out, signing in will also affect other apps and homes on this Mac.",
              "Використати акаунт Antigravity користувача Mac? Якщо потрібен вхід, він також діятиме для інших застосунків і домів цього користувача."))) {
              request("login", { confirm_mac_session: true });
            }
          }, "primary"));
      } else {
        setup.append(action(managed ? tr("Switch account", "Змінити акаунт") : tr("Sign in", "Увійти"), () => request("login"), "primary"));
      }
      const row = el("div", { class: "row" });
      if (agent.mode !== "off" && (agent.mode === "key" || !["qwen", "opencode"].includes(id)))
        row.append(action(tr("Check sign-in", "Перевірити вхід"), () => request("check")));
      if (managed) row.append(disconnect);
      if (agent.mode === "off" && !agent.shared_login) row.append(action(tr("Use host profile", "Використати профіль комп’ютера"), () => request("host")));
      setup.append(row);
      const advanced = el("details", { class: "connection-advanced" },
        el("summary", { text: tr("Terminal and installation", "Термінал і встановлення") }));
      const command = "anima cli-agents login " + id;
      advanced.append(note(tr("Run as the user of this home. Specify --home before cli-agents for a custom home.",
        "Виконай від користувача цього дому. Для іншої папки додай --home перед cli-agents.")),
        el("div", { class: "row" }, el("code", { text: command }),
        action(tr("Copy", "Копіювати"), () => copyText(command).catch(() => {}))));
      advanced.append(install);
      setup.append(advanced);
    }
    cancel.hidden = true;
    box.append(setup, status, browser, cancel, note(tr("Sign-in applies now. Save settings to change delegation.",
      "Вхід діє одразу. Щоб змінити дозвіл на делегування, збережи налаштування.")));
    render();
    if (agent.full || id === "opencode") box.append(note(agent.full ?
      tr("This agent has full access on this host.", "Цей агент має повний доступ на цьому комп’ютері.") :
      tr("OpenCode needs a separate grant on the host: anima cli-agents allow opencode --full-access",
        "Для OpenCode потрібен окремий дозвіл на комп’ютері Аніми — anima cli-agents allow opencode --full-access")));
    box.append(el("label", { class: "row" }, allowed, tr("Allow background tasks", "Дозволити фонові завдання")));
    if (!$("set-server-mode").checked) box.append(note(tr("Background tasks need Server Mode.", "Для фонових завдань потрібен серверний режим.")),
      action(tr("General settings", "Загальні налаштування"), () => setSettingsSection("general")));
  }

  function resultMessage(code) {
    return ({
      verified: tr("Access verified.", "Доступ підтверджено."),
      inbox_only: tr("Inbox access verified. SMTP is off.", "Доступ до скриньки підтверджено. SMTP вимкнено."),
      missing: tr("Enter a key or app password first.", "Спочатку введи ключ або пароль застосунку."),
      rejected: tr("Sign-in failed. Check the key and try again.", "Сервіс відхилив ключ. Перевір його та спробуй ще раз."),
      permission: tr("Access denied. Check permissions for this API.", "Доступ заборонено. Перевір дозволи для цього API."),
      limited: tr("Rate limit reached. Try again later.", "Досягнуто ліміту запитів. Спробуй пізніше."),
      custom: tr("Check unavailable for a custom API address.", "Для власної адреси API перевірка недоступна."),
      stale_mail: tr("Another edit changed the mailbox. Reopen Settings and check the mailbox before saving.",
        "Поштові налаштування змінилися. Відкрий налаштування заново й перевір скриньку перед збереженням."),
      reenter: tr("Enter the app password again for a new mailbox or server.", "Для нової скриньки чи сервера введи пароль застосунку ще раз."),
      mail_fields: tr("Check the email address, IMAP server and ports.", "Перевір адресу пошти, сервер IMAP і порти."),
      mail_inbox: t("email_problem_inbox"), imap: t("email_problem_server"), imap_login: t("email_problem_login"),
      smtp: tr("Inbox works. Check the SMTP host, port and TLS.", "Вхідна пошта працює. Перевір SMTP, порт і TLS."),
      smtp_login: tr("Inbox works. SMTP rejected the login.", "Вхідна пошта працює. SMTP відхилив логін або пароль."),
    })[code] || tr("Could not verify access. Try again later.", "Не вдалося перевірити доступ. Спробуй пізніше.");
  }

  function credentialActions(box, service) {
    const id = service.id, input = $(secretId(service)), source = connectionInfo.sources[id];
    const status = el("div", { class: "connection-result", role: "status" });
    const check = action(tr("Check connection", "Перевірити підключення"), async () => {
      const version = ++connectionVersion;
      check.disabled = true;
      status.textContent = tr("Checking…", "Перевіряю…");
      status.classList.remove("ok");
      const data = { service: id, secret: input.value.trim() };
      if (data.secret) unverifiedDrafts.add(id);
      if (id === "email") {
        for (const [field, key] of [["address", "address"], ["username", "username"], ["imap", "imap_host"], ["smtp", "smtp_host"]]) {
          data["email_" + key] = $("set-email-" + field).value.trim();
        }
        completeMailEdit(data);
      }
      let result;
      try {
        result = (await api("/api/connections/check", { method: "POST", body: JSON.stringify(data) })).result;
      } catch (_) { result = "unavailable"; }
      if (version !== connectionVersion) return;
      check.disabled = false;
      const verified = ["verified", "inbox_only"].includes(result);
      if (verified) unverifiedDrafts.delete(id);
      status.classList.toggle("ok", verified);
      status.textContent = resultMessage(result);
    }, "primary");
    check.hidden = !connectionInfo.checks.includes(id);
    const remove = action("", () => {
      if (removedCredentials.has(id)) removedCredentials.delete(id);
      else {
        if (!confirm(tr("Remove the saved credential for ", "Видалити збережені дані входу для ") + service.name + "? " +
          tr("After Save, external credentials may still apply.", "Після збереження можуть діяти дані з оточення."))) return;
        input.value = "";
        removedCredentials.add(id);
        unverifiedDrafts.delete(id);
      }
      update();
    });
    remove.hidden = source !== "saved";
    const hint = note("");
    function update() {
      connectionVersion++;
      status.textContent = "";
      $("service-status").textContent = connectionStatus(service);
      const pending = removedCredentials.has(id);
      check.disabled = pending;
      remove.textContent = pending ? tr("Undo removal", "Скасувати видалення") : tr("Remove saved credential", "Видалити збережені дані");
      hint.textContent = pending ? tr("Will be removed when you save.", "Дані буде видалено після збереження.") :
        source === "external" ? tr("Set outside this form. A saved value takes priority. Manage the original in the environment or provider settings.",
          "Задано поза формою. Нове значення матиме пріоритет. Початкове змінюється в оточенні або конфігурації провайдера.") :
        source === "saved" ? tr("Leave blank to keep the current value.", "Залиш поле порожнім, щоб зберегти чинне значення.") : "";
    }
    box.addEventListener("input", update);
    update();
    box.append(hint, el("div", { class: "row" }, check, remove), status,
      note(tr("Save encrypts the credential on Anima’s host. Checking does not save it.",
        "Під час збереження Аніма шифрує дані входу на своєму комп’ютері. Перевірка їх не зберігає.")));
  }

  function catalogError(code) {
    return ({
      exists: tr("This name or address is in use. Check MCP settings.", "Цю назву або адресу вже використано. Перевір налаштування MCP."),
      resident: tr("Choose a current resident.", "Вибери наявного мешканця."),
      address: tr("Enter a public HTTPS address without parameters and a short Latin name.",
        "Введи публічну HTTPS-адресу без параметрів і коротку назву латиницею."),
      origin: tr("For sign-in, open Anima on localhost or over HTTPS.", "Для входу відкрий Аніму на localhost або через HTTPS."),
      login: tr("This service requires sign-in. Choose automatic or use its key.", "Сервіс потребує входу. Обери автоматичний спосіб або вкажи ключ."),
      changed: tr("This connection changed. Reopen Connections.", "Підключення змінилося. Відкрий розділ «Підключення» ще раз."),
      permissions: tr("The granted permissions differ from those requested. Review them and sign in again.",
        "Надані дозволи відрізняються від запитаних. Перевір їх і ввійди знову."),
      registration: tr("Automatic sign-in unavailable. Check the service’s MCP instructions or use a token by URL.",
        "Автоматичний вхід недоступний. Перевір інструкцію сервісу або додай його за адресою з токеном."),
      google: tr("Choose the Google web client JSON with this redirect address.", "Вибери JSON вебклієнта Google із цією адресою повернення."),
      services: tr("Select at least one Google service.", "Вибери хоча б один сервіс Google."),
      key: tr("Enter a valid key without spaces.", "Введи чинний ключ без пробілів."),
      header: tr("Use a key header such as X-API-Key.", "Вкажи заголовок ключа, наприклад X-API-Key."),
      expired: tr("Sign-in expired. Start again.", "Час входу вичерпано. Почни ще раз."),
      denied: tr("Access was not granted.", "Доступ не надано."),
      exchange: tr("Could not complete sign-in. Check the app settings and try again.", "Не вдалося завершити вхід. Перевір налаштування застосунку й повтори спробу."),
      probe: tr("Could not get tools. Check the address, access and enabled APIs.", "Не вдалося отримати інструменти. Перевір адресу, доступ та ввімкнені API."),
      storage: tr("Could not encrypt this connection. Check Anima’s key storage.", "Не вдалося зашифрувати підключення. Перевір сховище ключів Аніми."),
      empty: tr("The service returned no tools. Check permissions.", "Сервіс не повернув інструментів. Перевір дозволи."),
    })[code] || tr("Could not confirm the connection. Check the list before retrying.", "Не вдалося підтвердити підключення. Перевір список перед повторною спробою.");
  }

  // A slow connection can complete after Back. Refresh the list without replacing another open form.
  async function refreshCatalog() {
    if (!$("settings-dialog").open || activeSettingsSection !== "connections") return;
    const info = connectionInfo;
    try {
      const current = await api("/api/connections");
      if (!info || info !== connectionInfo || !$("settings-dialog").open || activeSettingsSection !== "connections") return;
      Object.assign(info, current);
      if (!$("connection-directory").hidden) showDirectory(true);
      return current;
    } catch (_) { /* The next visit loads the authoritative list. */ }
  }

  function googleWorkspaceFields(box, bundle) {
    box.cleanup?.();
    box.replaceChildren();
    box.classList.add("catalog-detail");
    const advanced = () => setSettingsSection("mcp");
    const currentServices = () => {
      const linked = connectionInfo?.connected || [];
      return (connectionInfo?.catalog || []).filter(s => s.auth === "google"
        && !linked.some(entry => entry.url === s.url && entry.service !== s.id)).map(s => ({
        ...s, catalog: true, noKey: true,
        link: linked.find(entry => entry.service === s.id && entry.url === s.url),
        sub: authLabel("google"),
      }));
    };
    const services = currentServices();
    const connected = services.filter(s => s.link);
    const available = services.filter(s => !s.link);
    const statusEl = $("service-status");
    if (statusEl) statusEl.textContent = connectionStatus({ ...bundle, googleServices: services });

    const result = el("div", { class: "connection-result", role: "status" });

    if (connected.length) {
      const listWrap = el("div", { class: "google-connected-list" });
      for (const item of connected) {
        const row = homeState.mcp_servers?.find(s => s.id === item.link.id);
        const residents = row?.allowed_beings?.map(rid => homeState.beings.find(b => b.id === rid)?.name || rid) || [];
        const meta = row ? (residents.join(", ") || tr("All residents", "Усі мешканці")) + " · "
          + t("mcp_tools").replace("#", row.tools_cache?.length || 0) : item.url;
        const itemResult = el("div", { class: "connection-result", role: "status" });
        const sharedWith = item.link.grant_owner ? connected.filter(other =>
          other !== item && other.link.grant_owner === item.link.grant_owner).map(other => other.name) : [];
        const groupWarning = () => note(tr(
          "This changes the shared sign-in. Sign in again to keep using ",
          "Спільний вхід зміниться. Щоб далі користуватися цими сервісами, увійди в них знову — "
        ) + sharedWith.join(", ") + ".");
        const reauth = action(tr("Sign in again", "Увійти знову"), () => {
          box.cleanup?.();
          box.replaceChildren();
          const backToBundle = action(tr("‹ Google Workspace", "‹ Google Workspace"), () => googleWorkspaceFields(box, bundle));
          const subBox = el("div", { class: "catalog-form" });
          box.append(backToBundle, el("strong", { text: item.name }));
          if (sharedWith.length) box.append(groupWarning());
          box.append(subBox);
          catalogFields(subBox, { ...item, target: item.link, link: null, sub: authLabel("google") });
          box.cleanup = () => subBox.cleanup?.();
          $("connections-pane").scrollTop = 0;
        });
        const remove = action(tr("Disconnect", "Від’єднати"), () => {
          remove.hidden = true;
          const confirmBtn = action(tr("Confirm disconnect", "Підтвердити від’єднання"), async () => {
            confirmBtn.disabled = true;
            try {
              await api("/api/mcp/" + item.link.id + "/delete", { method: "POST", body: "{}" });
              await Promise.all([loadState().catch(() => {}), refreshCatalog()]);
              if (box.isConnected) googleWorkspaceFields(box, bundle);
            } catch (error) {
              if (error.status === 404 && box.isConnected) {
                await Promise.all([loadState().catch(() => {}), refreshCatalog()]);
                if (box.isConnected) googleWorkspaceFields(box, bundle);
                return;
              }
              remove.hidden = false;
              itemResult.replaceChildren(note(t("no_connection")));
            }
          }, "danger");
          itemResult.replaceChildren(note(tr("Remove local access now? To revoke the grant, also remove Anima in Google.",
            "Видалити локальний доступ зараз? Щоб відкликати дозвіл, також видали Аніму в налаштуваннях Google.")),
            ...(sharedWith.length ? [groupWarning()] : []),
            el("div", { class: "row" }, confirmBtn, action(tr("Cancel", "Скасувати"), () => {
              itemResult.replaceChildren(); remove.hidden = false;
            })));
        }, "danger");
        listWrap.append(el("div", { class: "google-connected-row", "data-google-connected": item.id },
          el("div", { class: "section-row" },
            el("div", { class: "google-connected-info" },
              el("strong", { text: item.name }),
              el("span", { class: "muted", text: meta })),
            el("span", { class: "connection-status", text: connectionStatus(item) })),
          el("div", { class: "row" }, reauth, action(tr("Manage tools", "Інструменти"), advanced), remove),
          itemResult));
      }
      box.append(el("div", { class: "field-label", text: tr("Connected Google services", "Підключені сервіси Google") }), listWrap);
    }

    if (!available.length) {
      box.append(note(tr("All Google Workspace services are connected.", "Усі сервіси Google Workspace вже підключено.")),
        el("div", { class: "row" }, action(tr("Manage tools", "Керувати інструментами"), advanced)));
      box.cleanup = () => {};
      return;
    }

    const form = el("div", { class: "catalog-form" });
    const field = (label, node) => el("label", { class: "catalog-field" }, el("span", { class: "field-label", text: label }), node);
    const input = (name, type = "text") => el("input", { id: "catalog-" + name, type, autocomplete: "off", spellcheck: "false" });
    const checkboxes = [];
    const picker = el("div", { class: "google-picker", id: "google-picker" });
    for (const item of available) {
      const cb = el("input", { type: "checkbox", value: item.id, "data-google-service": item.id });
      checkboxes.push(cb);
      picker.append(el("label", { class: "google-option" },
        cb,
        el("span", { class: "google-option-copy" },
          el("strong", { text: item.name }),
          el("span", { class: "muted", text: tr("Read only", "Лише читання") }))));
    }
    const toggleAll = action(tr("Select all", "Обрати всі"), () => {
      const next = checkboxes.some(cb => !cb.checked);
      for (const cb of checkboxes) cb.checked = next;
      syncSelection();
    });
    toggleAll.id = "google-select-all";
    form.append(
      el("div", { class: "section-row" },
        el("span", { class: "field-label", text: connected.length ?
          tr("Add more Google services in one sign-in", "Додати ще сервіси Google одним входом") :
          tr("Choose Google services to connect in one sign-in", "Обери сервіси Google для підключення одним входом") }),
        toggleAll),
      picker,
      note(tr("Selected services share one read-only sign-in. Connect them individually if you want to manage their access separately.",
        "Вибрані сервіси матимуть спільний вхід лише для читання. Для незалежного керування доступом підключай їх по одному.")));

    const resident = el("select", { id: "catalog-resident" });
    for (const b of homeState.beings) resident.append(el("option", { value: b.id, text: b.name }));
    resident.value = activeBeingId;
    form.append(field(tr("Who can use these tools", "Кому надати інструменти"), resident),
      note(tr("The selected resident can use the tools within your granted permissions.",
        "Вибраний мешканець зможе самостійно користуватися інструментами в межах наданих дозволів.")));

    const file = input("google", "file");
    file.accept = ".json,application/json";
    const redirect = location.origin + "/connect/return/google";
    const anotherGoogle = connected.length > 0;
    const copy = action(tr("Copy address", "Скопіювати адресу"), async () => {
      try { await copyText(redirect); copy.textContent = tr("Copied", "Скопійовано"); }
      catch (_) { result.textContent = tr("Select and copy the address above.", "Виділи й скопіюй адресу вище."); }
    });
    const setup = el("details", { class: "connection-advanced" },
      el("summary", { text: anotherGoogle ? tr("Use another Google client", "Використати інший клієнт Google") :
        tr("Set up Google once", "Одноразове налаштування Google") }),
      note(tr("1. Enable the APIs. Create a web client for an AI agent.", "1. Увімкни API та створи вебклієнт для ШІ-агента.")),
      linkOut("https://console.cloud.google.com/auth/overview/personal?apis=ws,wsmcp,tasksmcp&clientType=web&isAgent=true", tr("Open Google Cloud", "Відкрити Google Cloud")),
      note(tr("2. Add this authorized redirect URI.", "2. Додай цю дозволену адресу переспрямування.")),
      el("code", { class: "catalog-address", text: redirect }), copy,
      field(tr("3. Choose the downloaded client JSON", "3. Вибери завантажений JSON клієнта"), file));
    setup.open = !anotherGoogle;
    if (anotherGoogle) form.append(note(tr("Use the existing Google app and grant access to the selected services.",
      "Використаємо наявний застосунок Google. Надай доступ до обраних сервісів.")));
    form.append(setup);

    const connect = action("", start, "primary");
    connect.id = "catalog-connect";
    const footer = el("div", { class: "settings-footer", id: "catalog-footer" },
      note(tr("Connecting takes effect immediately.", "Підключення діє одразу.")), connect);
    function selectedIds() { return checkboxes.filter(cb => cb.checked).map(cb => cb.value); }
    function syncSelection() {
      const count = selectedIds().length;
      const allChecked = checkboxes.length > 0 && count === checkboxes.length;
      toggleAll.textContent = allChecked ? tr("Clear", "Очистити") : tr("Select all", "Обрати всі");
      connect.textContent = count ?
        tr("Connect selected", "Підключити вибрані") + ` (${count})` :
        tr("Connect selected", "Підключити вибрані");
      if (count) result.replaceChildren();
    }
    picker.addEventListener("change", syncSelection);
    syncSelection();

    $("catalog-footer")?.remove();
    $("settings-form").append(footer);
    box.append(form, result);

    let timer, ticket, popup, retries = 0;
    const recovery = note("");
    const cancel = () => {
      clearTimeout(timer);
      if (ticket) catalogPost("cancel", { ticket }).catch(() => {});
      ticket = null;
      popup?.close();
      popup = null;
    };
    box.cleanup = () => { footer.remove(); cancel(); file.value = ""; };
    function fail(error) {
      cancel();
      form.hidden = footer.hidden = false;
      connect.disabled = false;
      result.classList.remove("ok");
      result.textContent = catalogError(error.message);
      result.scrollIntoView({ block: "nearest" });
    }
    function labelFor(svcId) {
      return services.find(s => s.id === svcId)?.name || svcId;
    }
    function done(reply) {
      ticket = null;
      popup?.close();
      popup = null;
      if (reply.retry) {
        for (const cb of checkboxes) cb.checked = reply.retry.includes(cb.value);
        syncSelection();
        form.hidden = footer.hidden = false;
        connect.disabled = false;
        result.textContent = tr("Could not verify ", "Не вдалося перевірити ") + reply.failed.map(labelFor).join(", ")
          + tr(". Nothing saved. Sign in again for the remaining selection.",
            ". Нічого не збережено. Увійди знову для решти вибраних сервісів.");
        result.scrollIntoView({ block: "nearest" });
        return;
      }
      file.value = "";
      loadState().catch(() => {});
      if (!box.isConnected) { refreshCatalog(); return; }
      Object.assign(connectionInfo, reply);
      form.remove();
      footer.remove();
      const updated = currentServices();
      if (statusEl) statusEl.textContent = connectionStatus({ ...bundle, googleServices: updated });
      const installedNames = (reply.installed || []).map(row => labelFor(row.service));
      const summaryText = (installedNames.length ?
        tr("Connected: ", "Підключено: ") + installedNames.join(", ") :
        tr("Connected", "Підключено")) + " · " + t("mcp_tools").replace("#", reply.count);
      const children = [el("strong", { text: summaryText })];
      children.push(el("div", { class: "row" },
        action(tr("Manage tools", "Керувати інструментами"), advanced),
        action(tr("Google Workspace", "Сервіси Google"), () => googleWorkspaceFields(box, bundle))));
      result.classList.add("ok");
      result.replaceChildren(...children);
    }
    async function poll() {
      const current = ticket;
      try {
        const reply = await catalogPost("finish", { ticket, resume: true });
        if (ticket !== current) { if (!reply.pending) refreshCatalog(); return; }
        retries = 0;
        recovery.textContent = "";
        if (reply.pending) timer = setTimeout(poll, 1400);
        else done(reply);
      } catch (e) {
        if (ticket !== current) return;
        if (e.status && e.status < 500 && ![408, 429].includes(e.status)) { fail(e); return; }
        recovery.textContent = tr("Connection interrupted. Retrying…", "Зв’язок перервався. Повторюю спробу…");
        timer = setTimeout(poll, Math.min(12000, 1200 * 2 ** Math.min(retries++, 4)));
      }
    }
    async function start() {
      const picked = selectedIds();
      if (!picked.length) { fail(Error("services")); return; }
      const data = { service: "google-workspace", services: picked, being: resident.value };
      connect.disabled = true;
      form.hidden = footer.hidden = true;
      result.classList.remove("ok");
      result.textContent = tr("Preparing sign-in…", "Готую вхід…");
      try {
        if (!window.isSecureContext) throw Error("origin");
        if (!anotherGoogle && !file.files.length) throw Error("google");
        popup = window.open("about:blank", "_blank");
        if (popup) popup.opener = null;
        if (file.files.length) {
          try {
            const json = file.files[0];
            if (json.size > 65536) throw Error();
            const { client_id, client_secret, redirect_uris } = JSON.parse(await json.text()).web;
            if (!client_id || !client_secret || !redirect_uris.includes(redirect)) throw Error();
            Object.assign(data, { client_id, client_secret });
          } catch (_) { throw Error("google"); }
        }
        if (!box.isConnected) return;
        const reply = await catalogPost("connect", data);
        if (!reply.ticket) { done(reply); return; }
        ticket = reply.ticket;
        retries = 0;
        recovery.textContent = "";
        if (!box.isConnected) { cancel(); return; }
        if (!window.isSecureContext) throw Error("origin");
        const signInURL = new URL(reply.authorize);
        if (signInURL.protocol !== "https:") throw Error("registration");
        if (popup && !popup.closed) popup.location.replace(signInURL.href);
        result.replaceChildren(note(popup && !popup.closed ?
          tr("Confirm access in Google, then return here.", "Підтвердь доступ у Google й повернись сюди.") :
          tr("Sign in using the link below, then return here.", "Увійди за посиланням нижче й повернись сюди.")),
          linkOut(signInURL.href, tr("Open sign-in", "Відкрити вхід")), recovery, action(tr("Cancel", "Скасувати"), () => {
            cancel(); form.hidden = footer.hidden = false; connect.disabled = false; result.replaceChildren();
          }));
        timer = setTimeout(poll, 1000);
      } catch (e) { fail(e); }
    }
  }

  function catalogFields(box, service) {
    if (service.googleBundle) { googleWorkspaceFields(box, service); return; }
    const { id, link, target } = service;
    box.classList.add("catalog-detail");
    const advanced = () => setSettingsSection("mcp");
    const result = el("div", { class: "connection-result", role: "status" });
    if (service.publisher) box.append(note(service.publisher), note(service.description));
    if (service.url) box.append(el("code", { class: "catalog-address", dir: "ltr", text: service.url }));
    if (link || target) {
      const row = homeState.mcp_servers?.find(s => s.id === (link || target).id);
      if (row) {
        const residents = row.allowed_beings?.map(id => homeState.beings.find(b => b.id === id)?.name || id) || [];
        box.append(note((residents.join(", ") || tr("All residents", "Усі мешканці")) + " · " + t("mcp_tools").replace("#", row.tools_cache?.length || 0)));
      }
    }
    if (link) {
      const manage = action(tr("Manage tools", "Керувати інструментами"), advanced);
      if (!link.editable && link.service === "legacy") {
        box.append(note(tr("Managed in the MCP editor.", "Налаштовано через редактор MCP.")), manage);
        return;
      }
      const update = action(["key", "bearer"].includes(link.method) ? tr("Replace key", "Замінити ключ") :
        tr("Sign in again", "Увійти знову"), () => {
        box.replaceChildren();
        const standalone = link.service === "custom" || link.service === "legacy";
        catalogFields(box, { ...service, id: standalone ? "custom" : id, target: link, link: null,
          auth: standalone ? undefined : service.auth, sub: standalone ? undefined : authLabel(service.auth) });
        $("connections-pane").scrollTop = 0;
      }, "primary");
      const remove = action(tr("Disconnect", "Від’єднати"), () => {
        remove.hidden = true;
        const confirm = action(tr("Confirm disconnect", "Підтвердити від’єднання"), async () => {
          confirm.disabled = true;
          try {
            await api("/api/mcp/" + link.id + "/delete", { method: "POST", body: "{}" });
            loadState().catch(() => {});
            if (box.isConnected) await loadConnections();
            else refreshCatalog();
          } catch (error) {
            if (error.status === 404 && box.isConnected) {
              await loadConnections();
              return;
            }
            remove.hidden = false;
            result.replaceChildren(note(t("no_connection")));
            const current = await refreshCatalog();
            if (box.isConnected && current && !current.connected.some(s => s.id === link.id)) {
              loadState().catch(() => {});
              showDirectory(true);
            }
          }
        }, "danger");
        result.replaceChildren(note(tr("Remove local access now? To revoke the grant, also remove Anima in the service.",
          "Видалити локальний доступ зараз? Щоб відкликати дозвіл, також видали Аніму в самому сервісі.")), confirm,
          action(tr("Cancel", "Скасувати"), () => { result.replaceChildren(); remove.hidden = false; }));
      }, "danger");
      box.append(el("div", { class: "row" }, service.auth === "public" ? null : update, manage, remove), result);
      return;
    }
    const form = el("div", { class: "catalog-form" });
    const field = (label, node) => el("label", { class: "catalog-field" }, el("span", { class: "field-label", text: label }), node);
    const input = (id, type = "text") => el("input", { id: "catalog-" + id, type, autocomplete: "off", spellcheck: "false" });
    const resident = el("select", { id: "catalog-resident" });
    for (const b of homeState.beings) resident.append(el("option", { value: b.id, text: b.name }));
    resident.value = activeBeingId;
    const custom = id === "custom", google = service.auth === "google";
    const address = input("url"), name = input("name");
    const method = el("select", { id: "catalog-method" });
    if (custom) {
      if (!service.url) {
        address.placeholder = "https://example.com/mcp";
        form.append(field(tr("Streamable HTTP address", "Адреса Streamable HTTP"), address));
      }
      name.placeholder = tr("Optional · defaults to the host name", "Необов’язково · типово домен сервісу");
      for (const m of ["auto", "oauth", "public", "bearer", "key"]) method.append(el("option", { value: m, text: authLabel(m) }));
      if (service.key_header) method.value = "key";
      if (target) method.value = ["key", "bearer"].includes(target.method) ? target.method : "oauth";
      else form.append(field(tr("Short name", "Коротка назва"), name));
      form.append(field(tr("Authentication", "Спосіб входу"), method));
    } else {
      form.append(note(service.sub));
    }
    const token = input("token", "password"), header = input("header"), file = input("google", "file");
    const fields = el("div", { class: "catalog-form" });
    const redirect = location.origin + "/connect/return/google";
    const anotherGoogle = connectionInfo.connected?.some(s => s.service.startsWith("google-"));
    const connect = action(tr("Connect", "Підключити"), start, "primary");
    connect.id = "catalog-connect";
    function configure() {
      result.replaceChildren();
      fields.replaceChildren();
      token.value = "";
      const auth = service.auth || method.value;
      if (auth === "bearer" || auth === "key") {
        const urls = { huggingface: "https://huggingface.co/settings/tokens",
          "developer-knowledge": "https://console.cloud.google.com/apis/library/developerknowledge.googleapis.com",
          "github-tools": "https://github.com/settings/tokens", cloudflare: "https://dash.cloudflare.com/profile/api-tokens",
          stripe: "https://dashboard.stripe.com/apikeys", context7: "https://context7.com/dashboard" };
        if (urls[id]) fields.append(linkOut(urls[id], id === "developer-knowledge" ?
          tr("Enable the API and create a restricted key", "Увімкни API та створи обмежений ключ") :
          tr("Create a key with limited access", "Створити ключ з обмеженим доступом")));
        if (custom && auth === "key") {
          const keepHeader = target?.method === "key";
          header.value = keepHeader ? "" : service.key_header || "X-API-Key";
          header.placeholder = keepHeader ? tr("Keep the current header", "Зберегти чинний заголовок") : "";
          fields.append(field(tr("Key header", "Заголовок ключа"), header));
        }
        fields.append(field(authLabel(auth), token), note(tr("Use a key issued by this service only. Anima encrypts it locally.",
          "Використай ключ лише від цього сервісу. Аніма зашифрує його локально.")));
      }
      if (google) {
        file.accept = ".json,application/json";
        const copy = action(tr("Copy address", "Скопіювати адресу"), async () => {
          try { await copyText(redirect); copy.textContent = tr("Copied", "Скопійовано"); }
          catch (_) { result.textContent = tr("Select and copy the address above.", "Виділи й скопіюй адресу вище."); }
        });
        const setup = el("details", { class: "connection-advanced" },
          el("summary", { text: anotherGoogle ? tr("Use another Google client", "Використати інший клієнт Google") :
            tr("Set up Google once", "Одноразове налаштування Google") }),
          note(tr("1. Enable the APIs. Create a web client for an AI agent.", "1. Увімкни API та створи вебклієнт для ШІ-агента.")),
          linkOut("https://console.cloud.google.com/auth/overview/personal?apis=ws,wsmcp,tasksmcp&clientType=web&isAgent=true", tr("Open Google Cloud", "Відкрити Google Cloud")),
          note(tr("2. Add this authorized redirect URI.", "2. Додай цю дозволену адресу переспрямування.")),
          el("code", { class: "catalog-address", text: redirect }), copy,
          field(tr("3. Choose the downloaded client JSON", "3. Вибери завантажений JSON клієнта"), file));
        setup.open = !anotherGoogle;
        if (anotherGoogle) fields.append(note(tr("Use the existing Google app and grant access to this service.", "Використаємо наявний застосунок Google. Надай доступ до цього сервісу.")));
        fields.append(setup);
      }
    }
    method.onchange = configure;
    configure();
    form.append(fields);
    if (target) form.append(note(tr("The current access stays in place until verification succeeds. Resident permissions are preserved.",
      "Чинний доступ збережеться до успішної перевірки. Список мешканців не зміниться.")));
    else form.append(field(tr("Who can use these tools", "Кому надати інструменти"), resident),
      note(tr("The selected resident can use the tools within your granted permissions.",
        "Вибраний мешканець зможе самостійно користуватися інструментами в межах наданих дозволів.")));
    const footer = el("div", { class: "settings-footer", id: "catalog-footer" },
      note(tr("Connecting takes effect immediately.", "Підключення діє одразу.")), connect);
    $("settings-form").append(footer);
    if (custom) form.append(action(tr("Local server or advanced settings", "Локальний сервер або інші параметри"), advanced));
    box.append(form, result);
    form.addEventListener("keydown", e => { if (e.key === "Enter" && e.target.tagName === "INPUT" && e.target !== file) {
      e.preventDefault(); connect.click();
    } });
    let timer, ticket, popup, retries = 0;
    const recovery = note("");
    const cancel = () => {
      clearTimeout(timer);
      if (ticket) catalogPost("cancel", { ticket }).catch(() => refreshCatalog());
      ticket = null;
      popup?.close();
      popup = null;
    };
    box.cleanup = () => { footer.remove(); cancel(); token.value = file.value = ""; };
    function fail(error) {
      cancel();
      form.hidden = footer.hidden = false;
      connect.disabled = false;
      result.textContent = catalogError(error.message);
      result.scrollIntoView({ block: "nearest" });
    }
    function done(reply) {
      ticket = null;
      popup?.close();
      popup = null;
      token.value = file.value = "";
      loadState().catch(() => {});
      if (!box.isConnected) { refreshCatalog(); return; }
      Object.assign(connectionInfo, reply);
      form.remove();
      footer.remove();
      const saved = reply.connected.find(s => s.id === reply.id);
      if (saved && !saved.enabled) {
        $("service-status").textContent = tr("Off", "Вимкнено");
        result.replaceChildren(note(tr("Access updated. The connection is still disabled.", "Доступ оновлено. Підключення залишається вимкненим.")),
          action(tr("Manage tools", "Керувати інструментами"), advanced));
        return;
      }
      $("service-status").textContent = tr("Connected", "Підключено");
      result.classList.add("ok");
      result.replaceChildren(el("strong", { text: tr("Connected · ", "Підключено · ") + t("mcp_tools").replace("#", reply.count) }),
        action(tr("Manage tools", "Керувати інструментами"), advanced));
    }
    async function poll() {
      const current = ticket;
      try {
        const reply = await catalogPost("finish", { ticket, resume: true });
        if (ticket !== current) { if (!reply.pending) refreshCatalog(); return; }
        retries = 0;
        recovery.textContent = "";
        if (reply.pending) timer = setTimeout(poll, 1400);
        else done(reply);
      } catch (e) {
        if (ticket !== current) return;
        if (e.status && e.status < 500 && ![408, 429].includes(e.status)) { fail(e); return; }
        recovery.textContent = tr("Connection interrupted. Retrying…", "Зв’язок перервався. Повторюю спробу…");
        timer = setTimeout(poll, Math.min(12000, 1200 * 2 ** Math.min(retries++, 4)));
      }
    }
    async function start() {
      const auth = service.auth || method.value;
      const data = target ? { service: id, replace_id: target.id, revision: target.revision } :
        { service: id, being: resident.value };
      if (custom) Object.assign(data, { name: name.value.trim(), url: service.url || address.value.trim(), auth });
      if (auth === "key" || auth === "bearer") data.token = token.value.trim();
      if (custom && auth === "key") data.header = header.value.trim();
      const login = auth === "oauth" || google;
      connect.disabled = true;
      form.hidden = footer.hidden = true;
      result.textContent = login ? tr("Preparing sign-in…", "Готую вхід…") : tr("Checking available tools…", "Перевіряю інструменти…");
      try {
        if (login) {
          if (!window.isSecureContext) throw Error("origin");
          if (google && !anotherGoogle && !file.files.length) throw Error("google");
          popup = window.open("about:blank", "_blank");
          if (popup) popup.opener = null;
        }
        if (google && file.files.length) {
          try {
            const json = file.files[0];
            if (json.size > 65536) throw Error();
            const { client_id, client_secret, redirect_uris } = JSON.parse(await json.text()).web;
            if (!client_id || !client_secret || !redirect_uris.includes(redirect)) throw Error();
            Object.assign(data, { client_id, client_secret });
          } catch (_) { throw Error("google"); }
        }
        if (!box.isConnected) return;
        const reply = await catalogPost("connect", data);
        if (!reply.ticket) { done(reply); return; }
        ticket = reply.ticket;
        retries = 0;
        recovery.textContent = "";
        if (!box.isConnected) { cancel(); return; }
        if (!window.isSecureContext) throw Error("origin");
        const signInURL = new URL(reply.authorize);
        if (signInURL.protocol !== "https:") throw Error("registration");
        if (popup && !popup.closed) popup.location.replace(signInURL.href);
        result.replaceChildren(note(popup && !popup.closed ?
          tr("Confirm access in the service, then return here.", "Підтвердь доступ у сервісі й повернись сюди.") :
          tr("Sign in using the link below, then return here.", "Увійди за посиланням нижче й повернись сюди.")),
          linkOut(signInURL.href, tr("Open sign-in", "Відкрити вхід")), recovery, action(tr("Cancel", "Скасувати"), () => {
            cancel(); form.hidden = footer.hidden = false; connect.disabled = false; result.replaceChildren();
          }));
        timer = setTimeout(poll, 1000);
      } catch (e) { fail(e); }
    }
  }

  function showService(service) {
    const { id, name, url } = service;
    const pane = $("connections-pane"), detail = $("connection-detail");
    const listTop = pane.scrollTop, previous = document.activeElement;
    $("connection-directory").hidden = true;
    detail.hidden = false;
    const back = action(tr("‹ All services", "‹ Усі сервіси"), () => {
      showDirectory(service.catalog);
      pane.scrollTop = listTop;
      if (previous?.isConnected && $("connection-directory").contains(previous)) {
        previous.focus({ preventScroll: true });
        return;
      }
      $("connection-list").querySelector(`[data-service="${id}"]`)?.focus({ preventScroll: true });
    });
    back.id = "connections-back";
    const box = el("div", { class: "settings-group", id: "service-fields" });
    const head = el("h3", { text: name, tabindex: "-1" });
    const status = note(connectionStatus(service));
    status.id = "service-status";
    status.dataset.forService = id;
    detail.append(back, el("div", { class: "section-row" }, head, status), box);
    if (service.catalog) catalogFields(box, service);
    else if (service.command) agentFields(box, service);
    else if (id === "chatgpt") {
      renderChatGPTBanner(homeState.chatgpt);
      box.append(borrow($("chatgpt-banner")), note(tr("Sign-in and sign-out take effect immediately.", "Вхід і вихід діють одразу.")));
    } else if (id === "email") emailFields(box);
    else if (id === "calendar") box.append(formField("set-cal-urls"), formField("set-cal-paths"), formField("set-cal-cli"));
    else {
      const address = $(`set-${id}-url`);
      if (address) {
        box.append(formField(address.id));
        if (settingsHome.hidden_addresses?.includes(id)) {
          const reset = action("", () => {
            if (resetAddresses.has(id)) resetAddresses.delete(id);
            else { resetAddresses.add(id); address.value = ""; }
            reset.refresh();
          });
          reset.id = "reset-address";
          reset.refresh = () => { reset.textContent = resetAddresses.has(id) ?
            tr("Undo address reset", "Скасувати скидання адреси") : tr("Reset saved address", "Скинути збережену адресу"); };
          reset.refresh();
          box.append(note(tr("A saved address is hidden. Enter a replacement or reset it, then save.",
            "Збережену адресу приховано. Введи нову або скинь адресу й збережи зміни.")), reset);
        } else if (settingsHome.external_addresses?.includes(id)) {
          box.append(note(tr("Address set in the environment.", "Адресу задано в оточенні.")));
        }
      }
      if (secretId(service)) box.append(formField(secretId(service)));
      if (url) box.append(linkOut(url, id === "telegram" ? tr("Open BotFather", "Відкрити BotFather") :
        id === "github" ? tr("Create a token", "Створити токен") : tr("Get an API key", "Отримати API-ключ")));
      if (id === "telegram") box.append(formField("set-tg-chat"), borrow($("tg-state")));
      if (id === "github") box.append(note(t("github_hint")));
      if (id === "opencode_go") box.append(note(tr(
        "Save your Go key, then open Models. Choose a reasoning level and click the model. Models that train on your input are excluded.",
        "Збережіть ключ Go й відкрийте «Моделі». Виберіть рівень міркування й натисніть модель. Моделі, що навчаються на ваших даних, виключено.")));
      if (id === "federation") box.append(action(t("snav_federation"), () => setSettingsSection("federation")));
    }
    if (secretId(service)) credentialActions(box, service);
    if (id === "email") box.append(formField("set-email-senders"), note(t("email_senders_hint")),
      formField("set-email-channel"), formField("set-email-triage"));
    if ((service.catalog || ["email", "calendar", "github"].includes(id)) && !$("set-connectors-enabled").checked) {
      box.append(note(id === "email" ? tr("Connectors are off. The two switches above still control automatic mail checks.",
        "Конектори вимкнено. Автоматичні перевірки пошти й далі залежать від двох перемикачів вище.") : t("mcp_connectors_off")), action(t("snav_integrations"), () => setSettingsSection("integrations")));
    }
    pane.scrollTop = 0;
    head.focus({ preventScroll: true });
  }


  /* ---- Split-Pane Settings & Dynamic Resource Lists ---- */
  function setSettingsSection(sec) {
    restoreConnectionFields();
    activeSettingsSection = sec || "general";
    if (activeSettingsSection === "connections") loadConnections();
    document.querySelectorAll("#settings-nav .settings-nav-btn").forEach((btn) => {
      choose(btn, btn.dataset.section === activeSettingsSection);
    });
    document.querySelectorAll(".settings-pane").forEach((pane) => {
      pane.classList.toggle("active", pane.dataset.pane === activeSettingsSection);
    });
  }

  function setStatusTag(id, ok, okText, offText) {
    const node = $(id);
    if (!node) return;
    node.textContent = ok ? okText : offText;
    node.classList.toggle("ok", Boolean(ok));
  }

  // A server is started without what the home does not have, and may call the key wrong that it never got.
  const noValue = (server) => (server.missing_keys?.length ? `⚠ ${t("mcp_no_value").replace("#", server.missing_keys.join(", "))}` : "");

  function renderSettingsDynamicLists(hs = homeState) {
    const mcps = hs?.mcp_servers || [];
    const peers = hs?.peers || [];
    const mons = activityData?.monitors || [];
    if ($("snav-mcp-count")) $("snav-mcp-count").textContent = String(mcps.length);
    if ($("snav-peers-count")) $("snav-peers-count").textContent = String(peers.length);

    setStatusTag("badge-connectors", hs?.connectors_enabled, t("tag_enabled"), t("fed_off"));
    const mailbox = (hs?.email_imap_host || hs?.email_address) && !hs?.email_password_configured && !hs?.email_maildir_path;
    const { email_configured: mail, email_problem: trouble } = hs?.connectors || {};
    setStatusTag("badge-email", mail && !trouble, t("tag_configured"),
      mail ? `⚠ ${t(`email_problem_${trouble}`)}` : t(mailbox ? "email_password_missing" : "check_disabled"));
    setStatusTag("badge-github", hs?.github_configured, t("tag_token"), t("tag_keyless"));
    const listener = hs?.federation_listener || "off";
    setStatusTag("badge-federation", listener === "open", t("fed_open"),
      ["off", "token"].includes(listener) ? t("fed_" + listener) : `${t("fed_closed")}: ${listener}`);

    // MCP list
    $("mcp-connectors-off").hidden = Boolean(hs?.connectors_enabled ?? true);
    const mcpBox = $("settings-mcp-list");
    if (mcpBox) {
      mcpBox.replaceChildren();
      if (!mcps.length) {
        mcpBox.appendChild(el("p", { class: "muted", text: t("act_none") }));
      } else {
        for (const s of mcps) {
          const target = s.transport === "http" ? s.url : `${s.command} ${(s.args || []).join(" ")}`.trim();
          const toolCount = (s.tools_cache || []).length;
          const residentList = hs?.beings || homeState?.beings || [];
          const allowedList = (s.allowed_beings || []).map((id) => residentList.find((b) => b.id === id)?.name || id);
          const scopeTag = allowedList.length ? t("mcp_only_beings").replace("#", allowedList.join(", ")) : "";
          const metaHeader = [
            s.transport,
            t("mcp_tools").replace("#", toolCount),
            s.social ? t("mcp_social_badge") : "",
            scopeTag,
          ].filter(Boolean).join(" · ");
          mcpBox.appendChild(
            el(
              "div",
              { class: "resource-row", "data-key": `mcp${s.id}` },
              el(
                "div",
                { class: "resource-meta" },
                el("strong", { text: `${s.name} (${metaHeader})` }),
                el("span", { text: [target, s.last_error && `⚠ ${s.last_error}`, noValue(s)].filter(Boolean).join(" · ") }),
              ),
              el(
                "div",
                { class: "row" },
                el("button", {
                  type: "button",
                  class: "btn small ghost",
                  text: t(s.social ? "mcp_social_on" : "mcp_social_off"),
                  onclick: (ev) => runButtonAction(ev, async () => {
                    await api(`/api/mcp/${encodeURIComponent(s.id)}/policy`, { method: "POST", body: JSON.stringify({ social: !s.social }) });
                    await loadState();
                  }),
                }),
                el("button", {
                  type: "button",
                  class: "btn small ghost",
                  text: t("mcp_sync"),
                  onclick: (ev) => runButtonAction(ev, async () => {
                    try {
                      const r = await api(`/api/mcp/${encodeURIComponent(s.id)}/sync`, { method: "POST", body: "{}" });
                      showToast(`${s.name}: ${t("mcp_tools").replace("#", r.tools_count || 0)}`);
                    } finally {
                      await loadState();
                    }
                  }),
                }),
                el("button", {
                  type: "button",
                  class: "btn small ghost",
                  text: t(s.enabled ? "disable" : "enable"),
                  onclick: (ev) => runButtonAction(ev, async () => {
                    await api(`/api/mcp/${encodeURIComponent(s.id)}/toggle`, { method: "POST", body: JSON.stringify({ enabled: !s.enabled }) });
                    await loadState();
                  }),
                }),
                el("button", {
                  type: "button",
                  class: "btn small danger",
                  ...removes(s.name),
                  onclick: (ev) => runButtonAction(ev, async () => {
                    await api(`/api/mcp/${encodeURIComponent(s.id)}/delete`, { method: "POST", body: "{}" });
                    showToast(`${t("removed")}: ${s.name}`);
                    await loadState();
                  }),
                }),
              ),
            ),
          );
        }
      }
    }

    // Peers list
    const peersBox = $("settings-peers-list");
    if (peersBox) {
      peersBox.replaceChildren();
      if (!peers.length) {
        peersBox.appendChild(el("p", { class: "muted", text: t("act_none") }));
      } else {
        for (const p of peers) {
          peersBox.appendChild(
            el(
              "div",
              { class: "resource-row", "data-key": `peer${p.name}` },
              el("div", { class: "resource-meta" }, el("strong", { text: p.name }), el("span", { text: p.url })),
              el(
                "div",
                { class: "row" },
                el("button", {
                  type: "button",
                  class: "btn small ghost",
                  text: t("peer_ping"),
                  onclick: (ev) => runButtonAction(ev, async () => {
                    const r = await api(`/api/peers/${encodeURIComponent(p.name)}/ping`, { method: "POST", body: "{}" });
                    showToast(`${p.name}: ${t("peer_online")} (${r.remote?.instance || "ok"})`);
                  }),
                }),
                el("button", {
                  type: "button",
                  class: "btn small danger",
                  ...removes(p.name),
                  onclick: (ev) => runButtonAction(ev, async () => {
                    await api(`/api/peers/${encodeURIComponent(p.name)}/delete`, { method: "POST", body: "{}" });
                    showToast(`${t("removed")}: ${p.name}`);
                    await loadState();
                  }),
                }),
              ),
            ),
          );
        }
      }
    }

    // Monitors list
    const monsBox = $("settings-monitors-list");
    if (monsBox) {
      $("settings-monitors-title").textContent = `${t("monitors_of")} ${overview?.being?.name || activeBeingId} (${activeBeingId})`;
      const route = triageRoute(activityData);
      $("settings-triage-route").textContent = route && `${route}. ${t("triage_rule")}`;
      monsBox.replaceChildren();
      if (!mons.length) {
        monsBox.appendChild(el("p", { class: "muted", text: t("act_none") }));
      } else {
        for (const m of mons) {
          monsBox.appendChild(
            el(
              "div",
              { class: "resource-row", "data-key": `monitor${m.id}` },
              el(
                "div",
                { class: "resource-meta" },
                el("strong", { text: `${m.name} [${m.kind}]` }),
                el("span", { text: `${t("mon_every").replace("#", m.interval_minutes)} · ${t(m.enabled ? "tag_enabled" : "fed_off").toLowerCase()}` }),
                troubleOf(m) ? el("span", { text: `⚠️ ${troubleOf(m)}` }) : null,
              ),
              el(
                "div",
                { class: "row" },
                el("button", {
                  type: "button",
                  class: "btn small ghost",
                  text: t("check_now"),
                  onclick: (ev) => runButtonAction(ev, () => checkMonitor(m)),
                }),
                el("button", {
                  type: "button",
                  class: "btn small ghost",
                  text: m.kind === "email_triage" ? `${t(m.enabled ? "triage_off" : "triage_on")} ${activeBeingId}` : t(m.enabled ? "disable" : "enable"),
                  onclick: (ev) => runButtonAction(ev, async () => {
                    await api(`/api/monitors/${m.id}/toggle`, { method: "POST", body: JSON.stringify({ enabled: !m.enabled }) });
                    await loadState();
                  }),
                }),
                el("button", {
                  type: "button",
                  class: "btn small danger",
                  ...removes(m.name),
                  onclick: (ev) => runButtonAction(ev, async () => {
                    await api(`/api/monitors/${m.id}/delete`, { method: "POST", body: "{}" });
                    showToast(`${t("removed")}: ${m.name}`);
                    await loadState();
                  }),
                }),
              ),
            ),
          );
        }
      }
    }
  }

  // The fields of an entry that is not added yet
  const NEW_ENTRY = { mcp: ["mcp-name", "mcp-command", "mcp-args", "mcp-url", "mcp-env-keys"], federation: ["peer-name", "peer-url"],
    monitors: ["mon-name", "mon-url"] };
  const clearNewEntry = (section) => NEW_ENTRY[section].forEach((id) => { $(id).value = ""; });
  const newEntry = (section) => NEW_ENTRY[section].filter((id) => !$(id).closest("[hidden]")).map((id) => $(id).value.trim()).join("\n");
  const adding = {};
  async function addEntry(section, path, entry) {
    // The home would replace the old entry of this name.
    const known = { mcp: homeState?.mcp_servers, federation: homeState?.peers, monitors: activityData?.monitors }[section] || [];
    if (known.some((one) => one.name.toLowerCase() === entry.name.toLowerCase())) throw new Error(t("name_taken").replace("#", entry.name));
    const sent = adding[section] = newEntry(section);
    try {
      const res = await api(path, { method: "POST", body: JSON.stringify(entry) });
      if (newEntry(section) === sent) clearNewEntry(section);  // the next one may be typed in already
      return res;
    } finally {
      delete adding[section];
    }
  }

  let settingsShown = {};
  let settingsHome = {};
  async function openSettings(section = "general") {
    // The CLI may have changed settings since this tab last looked.
    const hs = (await askState().catch(() => homeState));
    if ($("settings-dialog").open) return;  // clicked twice on a slow line
    if (!hs) return showToast(t("no_connection"));  // the usual values would look like his
    for (const secret of document.querySelectorAll("#settings-form input[type=password]")) secret.value = "";
    Object.keys(NEW_ENTRY).forEach(clearNewEntry);
    $("mcp-transport").dispatchEvent(new Event("change"));  // after "Back" the browser itself fills in the choice again, and tells nobody
    $("set-web-enabled").checked = Boolean(hs.web_enabled ?? true);
    $("set-server-mode").checked = Boolean(hs.server_mode ?? true);
    $("set-cli-agents").value = (hs.cli_agents || []).join(", ");
    $("set-cu-mode").value = hs.computer_use_mode || "ask";
    $("set-embedding-model").value = hs.embedding_model || "";
    $("set-lora-base").value = hs.lora_base_model || "";
    $("set-lora-auto").checked = Boolean(hs.lora_auto_monthly);
    $("set-tts-mode").value = hs.tts?.voice_mode || "auto";
    if ($("set-tts-rate")) $("set-tts-rate").value = String(hs.tts?.speaking_rate ?? 1.0);
    const tts = hs.tts;
    $("tts-status-line").textContent = tts?.configured
      ? ["Chirp 3 HD", `${t("tts_keys")}: ${tts.keys_count}`, `${t("tts_left")}: ${Number(tts.total_remaining_chars).toLocaleString()}`,
        `${t("tts_voice")}: ${tts.voice_default}`, `${t("tts_speed")}: ${Number(tts.speaking_rate ?? 1.0).toFixed(2)}×`].join(" · ")
      : t("tts_missing");
    $("set-tg-chat").value = hs.telegram_chat_id || "";
    $("tg-state").textContent = hs.telegram_problem ? `${t("tg_refused")}: ${hs.telegram_problem}` : hs.telegram_stranger ? t("tg_stranger").replaceAll("{id}", hs.telegram_stranger)
      : hs.telegram_chat_id ? "" : t("tg_first");
    if ($("set-task_routing")) $("set-task_routing").checked = Boolean(hs.task_routing_enabled);
    if ($("set-dream_hygiene")) $("set-dream_hygiene").checked = Boolean(hs.dream_hygiene_enabled);
    if ($("set-life-partner")) $("set-life-partner").checked = Boolean(hs.life_partner_mode ?? true);
    if ($("set-briefing-enabled")) $("set-briefing-enabled").checked = Boolean(hs.morning_briefing_enabled ?? true);
    if ($("set-briefing-time")) $("set-briefing-time").value = hs.morning_briefing_time || "08:30";
    if ($("set-life-checkin")) $("set-life-checkin").checked = Boolean(hs.life_checkin_enabled ?? true);
    if ($("set-user-timezone")) $("set-user-timezone").value = hs.user_timezone || "";
    if ($("set-quiet-start")) $("set-quiet-start").value = String(hs.quiet_hours_start ?? 23);
    if ($("set-quiet-end")) $("set-quiet-end").value = String(hs.quiet_hours_end ?? 8);
    if ($("set-connectors-enabled")) $("set-connectors-enabled").checked = Boolean(hs.connectors_enabled ?? true);
    if ($("set-cal-urls")) $("set-cal-urls").value = (hs.calendar_ics_urls || []).join("\n");
    if ($("set-cal-paths")) $("set-cal-paths").value = (hs.calendar_ics_paths || []).join("\n");
    if ($("set-cal-cli")) $("set-cal-cli").value = hs.calendar_cli_cmd || "";
    if ($("set-email-channel")) $("set-email-channel").checked = Boolean(hs.email_channel_enabled ?? true);
    if ($("set-email-triage")) $("set-email-triage").checked = Boolean(hs.email_triage_enabled ?? true);
    if ($("set-email-address")) $("set-email-address").value = hs.email_address || "";
    if ($("set-email-senders")) $("set-email-senders").value = (hs.email_allowed_senders || []).join(", ");
    if ($("set-email-imap")) $("set-email-imap").value = hs.email_imap_host || "";
    if ($("set-email-smtp")) $("set-email-smtp").value = hs.email_smtp_host || "";
    if ($("set-email-maildir")) $("set-email-maildir").value = hs.email_maildir_path || "";
    if ($("set-federation-enabled")) $("set-federation-enabled").checked = Boolean(hs.federation_enabled ?? true);
    if ($("set-fed-instance")) $("set-fed-instance").value = hs.federation_instance_name || "";
    if ($("set-fed-host")) $("set-fed-host").value = hs.federation_listen_host || "127.0.0.1";
    if ($("set-fed-port")) $("set-fed-port").value = String(hs.federation_listen_port ?? 8427);
    if ($("set-splash-url")) $("set-splash-url").value = hs.provider_urls?.splash || "";
    if ($("set-unsloth-url")) $("set-unsloth-url").value = hs.provider_urls?.unsloth || "";
    if ($("set-theme-select")) $("set-theme-select").value = themePref;
    initConnectionFields(hs);
    settingsShown = readSettingsForm();
    settingsHome = hs;
    renderSettingsDynamicLists(hs);
    drawn.set($("settings-form"), "");
    setSettingsSection(section);
    $("settings-dialog").showModal();
  }

  /* ---- Slash Command Autocomplete & Auto-Growing Composer ---- */
  function autoSizeTextarea(ta) {
    if (!ta) return;
    ta.style.height = "auto";
    ta.style.height = Math.min(200, Math.max(36, ta.scrollHeight)) + "px";
  }

  function updateSlashMenu() {
    const menu = $("slash-menu");
    const input = $("chat-input");
    if (!menu || !input) return;
    const val = input.value;
    if (!val.startsWith("/") || val.includes("\n")) {
      menu.hidden = true;
      return;
    }
    const q = val.toLowerCase();
    const matches = SLASH_COMMANDS.filter((cmd) => cmd.startsWith(q));
    if (!matches.length) {
      menu.hidden = true;
      return;
    }
    menu.replaceChildren();
    for (const cmd of matches) {
      menu.appendChild(
        el(
          "button",
          {
            type: "button",
            class: "slash-item",
            onclick: () => {
              input.value = cmd;
              menu.hidden = true;
              input.focus();
              if (!cmd.endsWith(" ")) {
                $("chat-form").requestSubmit();
              }
            },
          },
          el("strong", { text: cmd.trim() }),
          el("span", { text: t("cmd_" + cmd.slice(1).trim()) }),
        ),
      );
    }
    menu.hidden = false;
  }

  /* ---- SSE Live Event Bus (Debounced) ---- */
  function connectEvents() {
    let es = null;
    let heard = 0;
    let refreshTimer = null;
    let refreshInFlight = false;
    let refreshPending = false;
    const runRefresh = async () => {
      if (refreshInFlight) {
        refreshPending = true;
        return;
      }
      refreshInFlight = true;
      try {
        await loadState();
        if (live[0] === "no_connection") showLive("connected", "");  // some proxies never let the stream begin
      } catch (_) {
      } finally {
        refreshInFlight = false;
        if (refreshPending) {
          refreshPending = false;
          scheduleRefresh();
        }
      }
    };
    const scheduleRefresh = () => {
      if (refreshTimer) return;
      refreshTimer = setTimeout(() => {
        refreshTimer = null;
        runRefresh();
      }, 400);
    };
    const listen = () => {
      es = new EventSource("/api/events");
      heard = Date.now();
      es.addEventListener("ping", () => { heard = Date.now(); });
      es.addEventListener("open", () => {
        heard = Date.now();
        showLive("connected", "");
        scheduleRefresh();
      });
      es.addEventListener("error", () => showLive("no_connection", ""));
      [
        "episode_started", "being_thought", "tool_used", "message_to_creator", "message_from_creator",
        "episode_done", "episode_failed", "model_changed", "model_failover", "dream_started", "dream_done", "being_created",
        "animal_updated", "settings_updated", "home_status", "computer_use_requested", "computer_use_updated",
        "life_signal", "approval_requested", "approval_sending", "approval_decided", "subagent_updated", "peer_message_received",
      ].forEach((evt) => {
        es.addEventListener(evt, (e) => {
          heard = Date.now();
          try {
            const payload = JSON.parse(e.data);
            if (evt === "episode_started") showLive("waking_now", "");
            else if (evt === "tool_used") showLive("tool_call", payload.data.tool);
            else if (evt === "episode_done" || evt === "model_changed") showLive("connected", "");
            else if (evt === "episode_failed") showLive("", payload.data.error || t("action_failed"));
            else if (evt === "message_to_creator") {
              const news = `${residentName(payload.data.being_id)}: ${payload.data.content}`;
              if (payload.data.being_id === activeBeingId && activeTab === "letters") $("news").textContent = news;
              else if ($("toast").hidden) showToast(news.slice(0, 160));  // the mark stays, and what is shown just now may be an error
            } else if (evt === "approval_requested") $("news").textContent = `${t("act_approvals")}: ${payload.data.summary}`;
            else if (evt === "computer_use_requested") $("news").textContent = t("cu_requested");
          } catch (_) {}
          scheduleRefresh();
        });
      });
    };
    // A browser opens six connections to a home at most, so a tab that nobody sees must not keep one.
    const follow = () => {
      if (document.hidden) es?.close();
      else if (!es || es.readyState === EventSource.CLOSED) listen();
    };
    follow();
    document.addEventListener("visibilitychange", () => {
      follow();
      if (!document.hidden) scheduleRefresh();
    });
    // A sender may exit after claiming the letter with no further DB write.
    setInterval(() => {
      // If the computer of the home goes to sleep, nobody closes the connection. The home says something every five seconds.
      if (!document.hidden && es && es.readyState !== EventSource.CLOSED && Date.now() - heard > 20000) {
        es.close();
        if (Date.now() - answered > 15000) {  // some proxies keep back the news, and nothing else. An answer can be five seconds newer than the last news
          showLive("no_connection", "");
          silence.abort();
          silence = new AbortController();
        }
      }
      follow();
      if (!document.hidden && (!homeState || es.readyState !== EventSource.OPEN || Date.now() - heard > 8000 ||
          activityData?.recent_deliveries?.some((item) => item.status === "sending"))) scheduleRefresh();
    }, 5000);
  }

  /* ---- Event Listeners ---- */
  applyTheme(themePref);

  $("btn-theme")?.addEventListener("click", () => {
    const next = themePref === "auto" ? "dark" : (themePref === "dark" ? "light" : "auto");
    applyTheme(next);
  });
  $("set-theme-select")?.addEventListener("change", (e) => applyTheme(e.target.value));
  $("btn-toggle-sidebar")?.addEventListener("click", () => $("sidebar")?.classList.toggle("open"));
  // A tap on a scrolling feed may end without a synthesized click.
  const dismissSidebar = (e) => {
    if (!e.target.closest("#btn-toggle-sidebar")) closeSidebar();
  };
  document.querySelector(".workspace").addEventListener("pointerup", dismissSidebar);
  document.querySelector(".workspace").addEventListener("click", dismissSidebar);

  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape") closeSidebar();
    if ((e.metaKey || e.ctrlKey) && e.key === ",") {
      e.preventDefault();
      openSettings("general");
    }
  });

  document.querySelectorAll(".lang-btn").forEach((btn) => {
    btn.addEventListener("click", async () => {
      lang = btn.dataset.lang;
      localStorage.setItem("anima_ui_lang", lang);
      applyI18n();
      renderAttachPreview();
      try {
        await api("/api/settings", { method: "POST", body: JSON.stringify({ ui_language: lang }) });
      } catch (_) {}
    });
  });

  document.querySelectorAll(".tab").forEach((btn) => {
    choose(btn, btn.dataset.tab === activeTab);
    btn.addEventListener("click", () => {
      activeTab = btn.dataset.tab;
      document.querySelectorAll(".tab").forEach((b) => choose(b, b === btn));
      document.querySelectorAll(".panel").forEach((p) => p.classList.toggle("active", p.id === `panel-${activeTab}`));
      if (activeTab === "letters") autoSizeTextarea($("chat-input"));
      if (overview) renderAll();  // letters that he opens are no longer marked
    });
  });

  $("btn-attach-image").addEventListener("click", () => $("chat-image-input").click());
  $("btn-slash-trigger")?.addEventListener("click", () => {
    const input = $("chat-input");
    if (input.value.trim() && !input.value.startsWith("/")) return showToast(t("letter_first"));
    if (!input.value.startsWith("/")) input.value = "/";
    input.focus();
    updateSlashMenu();
  });

  $("chat-image-input").addEventListener("change", (e) => {
    const images = pendingImages;
    const files = Array.from(e.target.files || []);
    e.target.value = "";
    if (sending.has(activeBeingId) || activeBeingId !== requestedBeingId) return;
    if (files.length + images.length > 4) return showToast(t("image_limit"));
    // The home takes 8 MiB per image, and 15 MB per letter with the images as text, which is a third longer.
    if (files.some((file) => file.size > 8 * 2 ** 20) || [...images, ...files].reduce((sum, file) => sum + file.size, 0) > 11e6) {
      return showToast(t("image_size"));
    }
    for (const file of files) {
      const reader = new FileReader();
      const image = { name: file.name, size: file.size, mime_type: file.type || "image/jpeg" };
      images.push(image);
      reader.onloadend = () => {
        const result = String(reader.result || "");
        image.data_b64 = result.split(",", 2)[1] || "";
        image.failed = !image.data_b64;
        if (images !== pendingImages || !images.includes(image)) return;
        if (image.failed) showToast(t("image_read_error"));
        keepPhotos();
        renderAttachPreview();
        updateResidentControls();
      };
      reader.readAsDataURL(file);
    }
    keepNames(activeBeingId, images);
    keepSending(activeBeingId, null);  // it is another letter now
    renderAttachPreview();
    updateResidentControls();
  });

  $("chat-input").addEventListener("input", (e) => {
    keepDraft(activeBeingId, e.target.value);
    unanswered.delete(activeBeingId);  // what he types now is another letter, also if it gets the same words
    keepSending(activeBeingId, null);
    autoSizeTextarea(e.target);
    updateSlashMenu();
  });

  $("chat-input").addEventListener("keydown", (e) => {
    if (e.key === "Escape" && $("slash-menu") && !$("slash-menu").hidden) {
      $("slash-menu").hidden = true;
      return;
    }
    // An input method takes Enter for the word that it is composing. Safari tells it only by the number of the key.
    if (e.key !== "Enter" || e.shiftKey || e.isComposing || e.keyCode === 229) return;
    if (matchMedia("(pointer: coarse)").matches && $("slash-menu").hidden) return;  // a phone has no Shift+Enter for a new line
    e.preventDefault();
    $("chat-form").requestSubmit();
  });

  $("chat-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    if (slipped && e.submitter) return;  // Enter has no submitter
    const recipient = overview?.being?.id;
    if (!recipient || recipient !== activeBeingId || recipient !== requestedBeingId) return;
    const input = $("chat-input");
    let text = input.value.trim();
    if (!text && !pendingImages.length) return;
    if (text === "/") return;  // no command yet, and nothing to send
    const typed = text.toLowerCase();
    if (!$("slash-menu").hidden && !SLASH_COMMANDS.some((cmd) => cmd.trim() === typed)) {  // take the first one of the list
      input.value = SLASH_COMMANDS.find((cmd) => cmd.startsWith(typed)) ?? text;
      $("slash-menu").hidden = true;
      if (input.value.endsWith(" ")) return input.focus();  // it still needs a word
      text = input.value;
    }
    if (sending.has(recipient) || pendingImages.some(img => !img.data_b64)) return;
    const imgs = pendingImages.map((im) => ({ mime_type: im.mime_type, data_b64: im.data_b64 }));
    const typing = document.activeElement === input;
    const after = overview.messages?.at(-1)?.id || 0;  // somebody else may be shown when the answer comes
    if ($("slash-menu")) $("slash-menu").hidden = true;
    // The home may have the letter, and only its answer got lost. If he sends it again, it has the same number and arrives once.
    const letter = JSON.stringify([text, imgs]);
    const before = unanswered.get(recipient);
    const first = before?.letter === letter ? before : { letter, id: `${Date.now()}-${Math.random()}`, after };
    keepDraft(recipient, input.value);  // also commands selected from the menu
    sending.add(recipient);
    keepSending(recipient, first.after ?? after, first);  // by now it can stand among the letters that he sees
    updateResidentControls();
    try {
      const res = await api("/api/message", {
        method: "POST",
        body: JSON.stringify({ text: text || "[Image attached]", being_id: recipient, async: true, images: imgs, require_all_images: true, sent_id: first.id }),
      });
      keepDraft(recipient, "");
      keepNames(recipient, []);
      unanswered.delete(recipient);
      keepSending(recipient, null);  // after an error the home may have the letter all the same
      if (recipient === activeBeingId) {
        input.value = "";
        autoSizeTextarea(input);
        pendingImages = [];
        renderAttachPreview();
      } else {
        drafts.delete(recipient);
      }
      if (res.task_receipt?.ack) showToast(res.task_receipt.ack);
      if (res.paused) showToast(t("home_paused"));
      if (res.duplicate) showToast(t("letter_known"));
      if (res.reply) {
        commandReplies.push({
          being_id: recipient,
          sender_type: "system",
          after,
          content: res.reply,
          created_at: new Date().toISOString(),
        });
      }
      await loadState();
    } catch (err) {
      showToast(err.message);
    } finally {
      sending.delete(recipient);
      updateResidentControls();
      if (typing && document.activeElement === document.body && !input.disabled) input.focus();
    }
  });

  $("open-model-modal").addEventListener("click", () => {
    if (!overview || activeBeingId !== requestedBeingId) return;
    modelTarget = activeBeingId;
    $("apply-all-beings").checked = false;
    $("model-dialog").showModal();
    loadModelsDialog().catch((err) => showToast(err.message));
  });
  document.querySelectorAll("#model-role-switch .role-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      activeModelRole = btn.dataset.role;
      loadModelsDialog().catch((err) => showToast(err.message));
    });
  });
  $("btn-clear-role").addEventListener("click", () => applyModel("off"));
  function stopWatchingChatGPT() {
    chatgptVersion++;
    clearTimeout(chatgptPoll);
    chatgptPoll = null;
  }

  function watchChatGPT(delay = 2000) {
    const version = chatgptVersion;
    chatgptPoll = setTimeout(async () => {
      try {
        const st = await api("/api/chatgpt/status");
        if (version !== chatgptVersion) return;
        chatgptPoll = null;
        if (homeState) homeState.chatgpt = st;
        renderChatGPTBanner(st);
        if (st.pending?.state === "waiting" && !st.connected) return;
        if (st.connected) showToast(t("chatgpt_connected") + " (" + (st.email || "ChatGPT") + ")");
        else if (st.pending?.error) showToast(st.pending.error);
        if (activeSettingsSection === "connections" && !$("connection-directory").hidden) showDirectory();
        ($("model-dialog").open ? loadModelsDialog() : loadState()).catch(() => {});
      } catch (_) {
        if (version !== chatgptVersion) return;
        if ($("settings-dialog").open || $("model-dialog").open) watchChatGPT(Math.min(delay * 2, 10000));
        else stopWatchingChatGPT();
      }
    }, delay);
  }

  $("model-dialog").addEventListener("close", clearRedirect);
  $("chatgpt-redirect").addEventListener("keydown", e => {
    if (e.key === "Enter") {
      e.preventDefault();
      $("chatgpt-finish").click();
    }
  });
  $("chatgpt-finish").addEventListener("click", async () => {
    const version = chatgptVersion, input = $("chatgpt-redirect");
    const url = input.value.trim();
    input.value = "";
    try {
      const result = await api("/api/chatgpt/redirect", { method: "POST", body: JSON.stringify({ url }) });
      if (version !== chatgptVersion || $("chatgpt-remote").hidden) return;
      $("chatgpt-answer").textContent = result.accepted ? t("chatgpt_waiting") :
        tr("Use the full return URL from this sign-in attempt.", "Використай повну адресу повернення саме з цієї спроби входу.");
      if (result.accepted && !chatgptPoll) watchChatGPT();
    } catch (_) { showToast(t("no_connection")); }
  });
  $("btn-chatgpt-connect").addEventListener("click", async () => {
    try {
      stopWatchingChatGPT();
      clearRedirect();
      chatgptRevokeWarning = "";
      $("btn-chatgpt-connect").disabled = true;
      const local = ["127.0.0.1", "localhost", "[::1]"].includes(location.hostname);
      const res = await api("/api/chatgpt/connect", { method: "POST", body: JSON.stringify({ open_browser: local }) });
      homeState.chatgpt = { connected: false, pending: { state: "waiting", url: res.url } };
      renderChatGPTBanner(homeState.chatgpt);
      showToast(t("chatgpt_waiting"));
    } catch (err) {
      showToast(err.message);
    } finally { $("btn-chatgpt-connect").disabled = false; }
  });
  $("btn-chatgpt-disconnect").addEventListener("click", async () => {
    try {
      stopWatchingChatGPT();
      const res = await api("/api/chatgpt/disconnect", { method: "POST", body: "{}" });
      if (res && res.revoked === false) {
        const detail = res.revoke_error ? ` (${res.revoke_error})` : "";
        chatgptRevokeWarning = `${t("chatgpt_revoke_unconfirmed")}${detail}`;
        showToast(chatgptRevokeWarning);
      } else {
        chatgptRevokeWarning = "";
      }
      homeState.chatgpt = res.chatgpt;
      renderChatGPTBanner(res.chatgpt);
      ($("model-dialog").open ? loadModelsDialog() : loadState()).catch(() => {});
    } catch (err) {
      showToast(err.message);
    }
  });
  $("close-model-modal").addEventListener("click", () => $("model-dialog").close());
  $("btn-refresh-models").addEventListener("click", () => loadModelsDialog().catch((err) => showToast(err.message)));
  $("custom-model-form").addEventListener("submit", (e) => {
    e.preventDefault();
    const spec = $("custom-model-input").value.trim();
    if (spec || activeModelRole !== "primary") applyModel(spec || "off");
  });

  /* ---- Settings Navigation & Resource Actions ---- */
  $("btn-settings").addEventListener("click", () => openSettings("general"));
  $("btn-open-integrations")?.addEventListener("click", () => {
    closeSidebar();
    openSettings("mcp");
  });
  $("close-settings-modal").addEventListener("click", () => $("settings-dialog").close());
  document.querySelectorAll("#settings-nav .settings-nav-btn").forEach((btn) => {
    btn.addEventListener("click", () => setSettingsSection(btn.dataset.section));
  });

  $("mcp-transport")?.addEventListener("change", (e) => {
    const isHttp = e.target.value === "http";
    if ($("mcp-stdio-fields")) $("mcp-stdio-fields").hidden = isHttp;
    if ($("mcp-http-fields")) $("mcp-http-fields").hidden = !isHttp;
  });

  document.querySelectorAll("#mcp-presets [data-preset]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const p = MCP_PRESETS[btn.dataset.preset];
      if (!p) return;
      $("mcp-name").value = p.name;
      $("mcp-transport").value = p.transport;
      $("mcp-command").value = p.command;
      $("mcp-args").value = p.args;
      $("mcp-url").value = p.url;
      $("mcp-env-keys").value = p.env_keys;
      $("mcp-allow-private").checked = Boolean(p.allow_private);
      if ($("mcp-social")) $("mcp-social").checked = Boolean(p.social);
      if ($("mcp-allowed-beings")) $("mcp-allowed-beings").value = p.allowed_beings || "";
      $("mcp-transport").dispatchEvent(new Event("change"));
    });
  });

  $("btn-add-mcp")?.addEventListener("click", (ev) => runButtonAction(ev, async () => {
    const transport = $("mcp-transport").value;
    const envList = $("mcp-env-keys").value.split(",").map((x) => x.trim()).filter(Boolean);
    const allowedBeings = ($("mcp-allowed-beings")?.value || "").split(",").map((x) => x.trim()).filter(Boolean);
    const res = await addEntry("mcp", "/api/mcp", {
      name: $("mcp-name").value.trim(),
      transport,
      command: $("mcp-command").value.trim(),
      args: $("mcp-args").value.trim(),  // the home takes it apart, also a line as in a terminal
      url: $("mcp-url").value.trim(),
      env_keys: envList,
      allow_private: $("mcp-allow-private").checked,
      social: Boolean($("mcp-social")?.checked),
      allowed_beings: allowedBeings,
      sync: true,
    });
    await loadState();
    showToast([`${t("added")}: ${res.server.name}`, res.sync?.ok ? t("mcp_tools").replace("#", res.sync.tools_count) : `⚠ ${res.sync?.error || ""}`,
      noValue(res.server), (homeState?.connectors_enabled ?? true) ? "" : t("mcp_connectors_off")].filter(Boolean).join(" · "));
  }));

  $("btn-add-peer")?.addEventListener("click", (ev) => runButtonAction(ev, async () => {
    const res = await addEntry("federation", "/api/peers", { name: $("peer-name").value.trim(), url: $("peer-url").value.trim() });
    showToast(`${t("added")}: ${res.peer.name}`);
    await loadState();
  }));

  $("btn-add-monitor")?.addEventListener("click", (ev) => runButtonAction(ev, async () => {
    const kind = $("mon-kind").value;
    const cfg = kind === "http" ? { url: $("mon-url").value.trim(), ...($("mon-changes").checked && { track_change: true }) } : {};
    const res = await addEntry("monitors", "/api/monitors", {
      being_id: activeBeingId,
      name: $("mon-name").value.trim(),
      kind,
      config: cfg,
      interval_minutes: Number($("mon-interval").value || 15),
    });
    $("mon-changes").checked = false;
    showToast(`${t("added")}: ${res.monitor.name}`);
    await loadState();
  }));

  function readSettingsForm() {
    const apiKeys = {};
    for (const [id, prov] of [["key-splash", "splash"], ["key-unsloth", "unsloth"], ["key-anthropic", "anthropic"], ["key-gemini", "gemini"],
      ["key-openai", "openai"], ["key-openrouter", "openrouter"], ["key-opencode_go", "opencode_go"]]) {
      const val = $(id).value.trim();
      if (val) apiKeys[prov] = val;
    }
    const split = (raw, at) => String(raw || "").split(at).map((s) => s.trim()).filter(Boolean);

    const payload = {
      web_enabled: $("set-web-enabled").checked,
      server_mode: $("set-server-mode").checked,
      cli_agents: split($("set-cli-agents").value.toLowerCase(), /[\s,]+/),
      computer_use_mode: $("set-cu-mode").value,
      embedding_model: $("set-embedding-model").value.trim(),
      lora_base_model: $("set-lora-base").value.trim(),
      lora_auto_monthly: $("set-lora-auto").checked,
      tts_voice_mode: $("set-tts-mode").value,
      tts_speaking_rate: Number($("set-tts-rate").value),
      api_keys: apiKeys,
    };
    // Emptied, the server goes back to the usual address.
    payload.provider_urls = { splash: $("set-splash-url").value.trim(), unsloth: $("set-unsloth-url").value.trim() };

    const tav = $("set-tavily").value.trim();
    if (tav) payload.tavily_api_key = tav;
    const groq = $("set-groq") ? $("set-groq").value.trim() : "";
    if (groq) payload.groq_api_key = groq;
    const gh = $("set-github-token") ? $("set-github-token").value.trim() : "";
    if (gh) payload.github_token = gh;
    const tsKey = $("set-typesafe").value.trim();
    if (tsKey) payload.typesafe_api_key = tsKey;
    const tgToken = $("set-tg-token").value.trim();
    if (tgToken) payload.telegram_bot_token = tgToken;
    payload.telegram_chat_id = $("set-tg-chat").value.trim();

    if ($("set-task_routing")) payload.task_routing_enabled = $("set-task_routing").checked;
    if ($("set-dream_hygiene")) payload.dream_hygiene_enabled = $("set-dream_hygiene").checked;
    if ($("set-life-partner")) payload.life_partner_mode = $("set-life-partner").checked;
    if ($("set-briefing-enabled")) payload.morning_briefing_enabled = $("set-briefing-enabled").checked;
    if ($("set-briefing-time") && $("set-briefing-time").value.trim()) payload.morning_briefing_time = $("set-briefing-time").value.trim();
    if ($("set-life-checkin")) payload.life_checkin_enabled = $("set-life-checkin").checked;
    if ($("set-user-timezone")) payload.user_timezone = $("set-user-timezone").value.trim();
    payload.quiet_hours_start = Number($("set-quiet-start").value);  // required, like the other numbers
    payload.quiet_hours_end = Number($("set-quiet-end").value);

    if ($("set-connectors-enabled")) payload.connectors_enabled = $("set-connectors-enabled").checked;
    if ($("set-cal-urls")) payload.calendar_ics_urls = split($("set-cal-urls").value, "\n");
    if ($("set-cal-paths")) payload.calendar_ics_paths = split($("set-cal-paths").value, "\n");
    if ($("set-cal-cli")) payload.calendar_cli_cmd = $("set-cal-cli").value.trim();

    if ($("set-email-channel")) payload.email_channel_enabled = $("set-email-channel").checked;
    if ($("set-email-triage")) payload.email_triage_enabled = $("set-email-triage").checked;
    if ($("set-email-address")) payload.email_address = $("set-email-address").value.trim();
    if ($("set-email-senders")) payload.email_allowed_senders = split($("set-email-senders").value, /[\n,]+/);
    if ($("set-email-imap")) payload.email_imap_host = $("set-email-imap").value.trim();
    if ($("set-email-smtp")) payload.email_smtp_host = $("set-email-smtp").value.trim();
    if ($("set-email-maildir")) payload.email_maildir_path = $("set-email-maildir").value.trim();

    if ($("set-federation-enabled")) payload.federation_enabled = $("set-federation-enabled").checked;
    if ($("set-fed-instance")) payload.federation_instance_name = $("set-fed-instance").value.trim();
    if ($("set-fed-token") && $("set-fed-token").value.trim()) payload.federation_token = $("set-fed-token").value.trim();
    payload.federation_listen_host = $("set-fed-host").value.trim();
    payload.federation_listen_port = Number($("set-fed-port").value);
    addConnectionChanges(payload);
    return payload;
  }

  // Enter in the fields of a new entry adds it. The form around them would save the settings and close.
  for (const [prefix, button] of [["mcp", "btn-add-mcp"], ["peer", "btn-add-peer"], ["mon", "btn-add-monitor"]]) {
    for (const field of document.querySelectorAll(`#settings-form input[id^="${prefix}-"]`)) {
      field.addEventListener("keydown", (e) => {
        if (e.key !== "Enter") return;
        e.preventDefault();
        $(button).click();
      });
    }
  }

  // The browser cannot point at a wrong value in a section that is not shown.
  $("settings-form").addEventListener("invalid", (e) => {
    const pane = e.target.closest(".settings-pane");
    if (pane && !document.querySelector(".settings-pane.active :invalid")) setSettingsSection(pane.dataset.pane);
  }, true);

  $("settings-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    if ($("service-fields")?.classList.contains("catalog-detail")) return;
    // Post only what was changed here: the CLI may have changed the rest while the dialog was open.
    const payload = readSettingsForm();
    const unfinished = Object.keys(NEW_ENTRY).find((section) => newEntry(section).trim() && newEntry(section) !== adding[section]);
    if (unfinished) {
      setSettingsSection(unfinished);
      return showToast(t("not_added"));
    }
    if (unverifiedDrafts.size) {
      const names = connectionGroups().flatMap(([, services]) => services).filter(s => unverifiedDrafts.has(s.id)).map(s => s.name);
      if (!confirm(names.join(", ") + ". " + tr("Access was not confirmed. Save these credentials anyway?",
        "Доступ не підтверджено. Усе одно зберегти ці дані входу?"))) return;
    }
    for (const [name, url] of Object.entries(settingsShown.provider_urls || {})) {
      if (payload.provider_urls?.[name] === url) delete payload.provider_urls[name];
    }
    if (payload.provider_urls && !Object.keys(payload.provider_urls).length) delete payload.provider_urls;
    for (const key of Object.keys(payload)) {
      if (JSON.stringify(payload[key]) === JSON.stringify(settingsShown[key])) delete payload[key];
    }
    if (Object.keys(payload).some(key => key.startsWith("email_")) || payload.remove_credentials?.includes("email")) completeMailEdit(payload);
    for (const id of resetAddresses) {
      const key = extraText[`set-${id}-url`];
      if (key) payload[key] = "";
      else (payload.provider_urls ??= {})[id] = "";
    }
    try {
      // A list may have changed while the dialog was open, for example by an approval. Then only what he has added or removed counts.
      const lists = Object.keys(payload).filter((key) => key !== "remove_credentials" && Array.isArray(payload[key]));
      const now = lists.length ? await api("/api/state") : {};
      for (const key of lists.filter((one) => JSON.stringify(now[one]) !== JSON.stringify(settingsHome[one]))) {
        const [was, mine] = [settingsShown[key], payload[key]];
        payload[key] = [...now[key].filter((x) => mine.includes(x) || !was.includes(x)), ...mine.filter((x) => !was.includes(x) && !now[key].includes(x))];
      }
      await api("/api/settings", { method: "POST", body: JSON.stringify(payload) });
      $("settings-dialog").close();
      showToast(t("saved"));
      await loadState();
    } catch (err) {
      showToast(err.message === "stale_mail" ? resultMessage("stale_mail") : err.message.startsWith("Enter the app password again") ? resultMessage("reenter") : err.message);
    }
  });

  /* ---- Sidebar & Topbar Actions ---- */
  $("btn-pause").addEventListener("click", (ev) => runButtonAction(ev, async () => {
    await api("/api/pause", { method: "POST", body: JSON.stringify({ paused: !homeState?.paused }) });
    await loadState();
  }));

  $("btn-wake").addEventListener("click", (ev) => runButtonAction(ev, async () => {
    await api("/api/wake", { method: "POST", body: JSON.stringify({ being_id: activeBeingId }) });
    showToast(t("waking_now"));
  }));

  $("btn-quick-briefing")?.addEventListener("click", (ev) => runButtonAction(ev, () => requestBriefing(activeBeingId)));

  $("btn-dream").addEventListener("click", (ev) => runButtonAction(ev, async () => {
    const res = await api("/api/dream", { method: "POST", body: JSON.stringify({ being_id: activeBeingId }) });
    showToast(res.skipped ? t(res.skipped === "busy" ? "dream_busy" : "dream_unreadable")
      : `${t("dream_done")}${t("dream_episodes")}: ${res.consolidated} → ${t("dream_insights")}: ${(res.insights || []).length}`);
    await loadBeing();
  }));

  $("btn-lora").addEventListener("click", (ev) => runButtonAction(ev, async () => {
    const res = await api("/api/export-lora", { method: "POST", body: JSON.stringify({ being_id: activeBeingId }) });
    showToast(`${t("lora_done")}: ${res.total_samples} (${res.output_dir})`);
  }));

  $("btn-train-lora").addEventListener("click", (ev) => runButtonAction(ev, async () => {
    showToast(t("lora_train_started"));
    const res = await api("/api/train-lora", { method: "POST", body: JSON.stringify({ being_id: activeBeingId }) });
    showToast(`${t("lora_train_done")}${res.adapter_path}`);
  }));

  $("btn-cu-revoke").addEventListener("click", endComputer);

  for (const dlg of [$("model-dialog"), $("settings-dialog")]) {
    let pressed = null;  // text selected with the mouse may end outside of the dialog
    dlg.addEventListener("pointerdown", (e) => { pressed = e.target; });
    dlg.addEventListener("click", (e) => {
      if (e.target === dlg && pressed === dlg) dlg.close();
    });
    dlg.addEventListener("close", () => { if (dlg.contains($("toast"))) inFront().append($("toast")); });  // he may not have read it yet
  }

  $("chat-input").value = keptDraft(activeBeingId);
  if ($("chat-input").value) autoSizeTextarea($("chat-input"));
  updateResidentControls();
  loadState().catch((err) => showToast(err.message)).finally(connectEvents);
})();
