# Claude Code Session Dashboard

[한국어](README.md)

## Who this is for

- You keep a Mac Mini or desktop **always on**, running [Claude Code](https://claude.ai/code)
- You often start sessions and leave your desk
- You want to check on sessions from your **phone or laptop** while away
- You want to **kick off new tasks** or **resume existing sessions** on your desktop remotely

This tool assumes you have one always-connected desktop as your Claude Code machine, and you monitor and dispatch work to it from other devices while on the go. Sessions started or resumed from the dashboard automatically get the `--remote-control` flag, so you can connect via [claude.ai/code](https://claude.ai/code) web app.

## What problem this solves

Claude Code is a terminal-based tool. When you start a session on your desktop and leave:

- **No way to check progress** — did it finish? did it error out?
- **Have to go back to the terminal** just to see the result
- Session finished? **Can't start a new one remotely**
- Hundreds of sessions piled up — **impossible to search** through JSONL files

This tool runs a web server on your desktop so you can browse and control sessions from any browser, on any device.

```
┌─────────────┐                    ┌──────────────────┐
│ On the go    │   VPN / LAN       │  Home / Office    │
│ Phone/Tablet │ ──────────────────▶│  Always-on desktop│
│ Laptop       │   Web dashboard    │  Claude Code here │
└─────────────┘                    └──────────────────┘

 ✓ Browse session conversations (markdown rendered)
 ✓ Start new sessions / resume existing ones / stop
 ✓ Connect to resumed sessions via claude.ai/code
 ✓ Full-text search across all conversations
 ✓ AI-generated session titles
```

### How remote work flows

When you want to work with Claude Code on your desktop while away:

1. Open the dashboard (`http://desktop-ip:18080`) in your phone/tablet/laptop browser
2. Tap **"Resume"** on an existing session, or start a new one with **"+ New Session"**
3. Open [claude.ai/code](https://claude.ai/code) web app — it connects to that session (`--remote-control` is automatic)
4. Continue the conversation from the web app

> **Note:** You don't run Claude Code CLI on the remote device. All sessions run on your desktop. Remote devices connect via the **claude.ai/code web app** or **Claude app's Code feature**.

## Screenshots

### Desktop

![Desktop Dashboard](screenshots/desktop-dashboard.png)
![Desktop Session](screenshots/desktop-session.png)
![Desktop Search](screenshots/desktop-search.png)

### Mobile (iPhone)

<p float="left">
  <img src="screenshots/mobile-dashboard.png" width="250" />
  <img src="screenshots/mobile-session.png" width="250" />
  <img src="screenshots/mobile-search.png" width="250" />
</p>

## Features

| Feature | Description |
|---------|-------------|
| **JSONL → HTML conversion** | Converts Claude Code session logs into markdown-rendered HTML pages |
| **Session dashboard** | Lists all sessions with titles, timestamps, duration, and message counts |
| **Full-text search** | Server-side search across all conversation history |
| **Auto-summarization** | Generates session titles using Claude Haiku API (optional) |
| **Session control** | Start, stop, and resume sessions from the web UI (macOS only) |
| **Dark mode** | Automatic light/dark theme |
| **Mobile-friendly** | Responsive layout with pull-to-refresh |
| **Export** | Download any session as a self-contained HTML file |
| **i18n** | Korean (default) and English UI |
| **Request log** | All requests logged to `active_server.log` (10MB × 5 rotation, polling endpoints excluded) — useful for incident triage |
| **New-session dedupe** | Same message within 30s reuses the first result — prevents duplicate sessions from double-tap or iOS auto-retry |
| **Auto PWA cache busting** | `convert_session.py` updates `sw.js` `CACHE_NAME` on every code change → users get the new version on next visit, no manual version bump. Only the list and search screens and the icon are cached; session pages always come from the server |
| **Images in messages become links** | Markdown images in a conversation are shown as links, not `<img>`, so opening a session page never loads an outside URL by itself |
| **Unreadable log lines** | A damaged line in a session log is skipped and the rest of the conversation is shown. The page header says "Skipped N unreadable line(s)" and the convert log records the count only (never the line). A last line still being written is read again on the next convert |
| **Backup script** | `backup.sh` — weekly compressed snapshot with retention policy (registerable as a cron job). The `img/` folder is excluded as derived data; optional Slack alert when its size exceeds the threshold |

## How is this different?

There are several great Claude Code log viewers ([clear-code](https://github.com/chatgptprojects/clear-code), [sniffly](https://github.com/chiphuyen/sniffly), [cclogviewer](https://github.com/Brads3290/cclogviewer), etc.). This project focuses on a different use case:

| | Most viewers | This project |
|---|---|---|
| **Access** | Desktop only | Phone, tablet, any browser |
| **Session control** | Read-only | Start, stop, resume from web UI |
| **Search** | Client-side or none | Server-side full-text JSONL search |
| **Titles** | Filename or first message | AI-generated summaries via Claude Haiku |
| **Multi-device** | Single machine | Primary + proxy for VPN setups |
| **Dependencies** | Node.js, Go, or npm | Python 3 stdlib only — zero dependencies |

## Quick Start

### Requirements

- **Python 3.8+** (stdlib only, no pip packages)
- **Claude Code** installed (session logs needed)
- **macOS** (for session control; viewer works on any OS)

### Install (one-time)

Just tell Claude Code:

> Clone https://github.com/sidoyu/claude-session-dashboard and run `./install.sh --auto`

Or run it yourself for interactive setup (API key, trust dialog, etc.):

```bash
git clone https://github.com/sidoyu/claude-session-dashboard.git
cd claude-session-dashboard
./install.sh
```

| Mode | Command | Use case |
|------|---------|----------|
| **Interactive** | `./install.sh` | Run it yourself. Configure API key, trust dialog step by step |
| **Auto** | `./install.sh --auto` | Claude Code runs it. Uses defaults, no prompts (does not turn on the global trust-dialog skip) |

For English UI, create `config.json` before running install:

```bash
cp -n config.example.json config.json   # keeps an existing config.json (and the projects_dir install.sh wrote)
# Edit config.json and set "lang": "en"
./install.sh
```

`install.sh` automatically:
1. Converts all Claude Code sessions to HTML
2. Registers a 1-minute cron sweep (only changed sessions are reconverted)
3. Registers a LaunchAgent (server auto-starts on login, restarts on crash)
4. Opens `http://localhost:18080` in your browser

After installation, **nothing else to do.** The server is always running, and HTML refreshes within one minute of a new session.

> **Why cron sweep?** The previous version used Claude Code's `Stop` hook for immediate conversion, but the hook can fire before the JSONL's final line is flushed to disk — causing the session-ending message to be missing from the HTML. cron sweep + `data-jsonl-size` comparison only reconverts changed sessions and avoids the race entirely. `install.sh` removes any legacy Stop hook automatically.

### Uninstall

```bash
./uninstall.sh
```

## Configuration

### config.json

```json
{
  "port": 18080,
  "bind": "127.0.0.1",
  "lang": "en",
  "claude_path": "~/.local/bin/claude",
  "machine_role": "auto",
  "proxy_target_ip": ""
}
```

| Field | Description | Default |
|-------|-------------|---------|
| `port` | Server port | `18080` |
| `bind` | Server bind address (IPv4). Default is local-only — set `"0.0.0.0"` to reach the dashboard from other devices over your VPN (the IP allowlist still applies) | `"127.0.0.1"` |
| `lang` | UI language (`"ko"` or `"en"`) | `"ko"` |
| `claude_path` | Path to `claude` CLI | `~/.local/bin/claude` |
| `machine_role` | `"auto"`, `"primary"`, or `"proxy"` | `"auto"` |
| `proxy_target_ip` | Primary server IP (multi-machine only) | `""` |
| `projects_dir` | Session folder to read (absolute path). `install.sh` writes it when run with `CLAUDE_PROJECTS_DIR` set; the environment variable still wins when present. Remove it to go back to the default folder. If the chosen folder (this value or the environment variable) is missing or not a folder, it is an error rather than zero sessions (conversion and search fail) | _(none — the folder for sessions started in your home directory)_ |

### Environment variables

| Variable | Description | Default |
|----------|-------------|---------|
| `ANTHROPIC_API_KEY` | For auto-summarization (optional) | _(none)_ |
| `CLAUDE_DASHBOARD_LANG` | UI language override | `ko` |
| `CLAUDE_DASHBOARD_TZ` | Timezone offset from UTC | `9` (KST) |
| `CLAUDE_PROJECTS_DIR` | Override projects directory (converter and server alike). One folder is read; sessions started in other working folders are not included. Run `install.sh` with it set and it is saved as `projects_dir` in `config.json`, so cron and the LaunchAgent read the same folder | _(`projects_dir` in `config.json`; else the folder for sessions started in your home directory; else the first folder in sorted order under `~/.claude/projects`)_ |
| `CC_DASH_BIND` | Server bind address (overrides `bind` in `config.json`, IPv4) | `127.0.0.1` |
| `CC_DASH_IDLE_EXIT_SECS` | Exit the server after N seconds without an allowed request (positive integer, 300+ recommended — a backstop for launcher-managed lifecycles) | _(unset — disabled)_ |

### Multi-machine setup (advanced)

For multiple Macs connected via Tailscale or another VPN:

1. **Primary machine** (where Claude Code runs): set `"bind": "0.0.0.0"` in `config.json` — the default (`127.0.0.1`) is local-only, so the secondary machine and other devices cannot connect (connection refused). The IP allowlist still applies.
2. **Secondary machine**: set in `config.json`:

```json
{
  "machine_role": "proxy",
  "proxy_target_ip": "100.x.x.x"
}
```

The secondary machine then forwards all requests to the primary. Use the VPN (Tailscale) IP for `proxy_target_ip` and for the link between the two machines — the primary's allowlist checks the proxy's source IP, so a LAN IP would get `403` (add that range to the primary's `allow_cidr` if you must, at the cost of a weaker allowlist).

> Note: a proxy machine is essentially "secondary browser → primary IP" automated. You can also just open `http://100.x.x.x:18080/` directly from the secondary machine's browser and skip the proxy entirely. Use the proxy only when you want LaunchAgent auto-start, a `localhost` bookmark, or other local conveniences.

### HTTPS

This server is intentionally HTTP. Tailscale provides end-to-end WireGuard encryption, and the IPs are mesh-private (unreachable from the public internet), so adding TLS provides little extra value. If you need a real certificate, use `tailscale cert` + Let's Encrypt.

### Backups

Register `backup.sh` in cron for weekly snapshots:

```cron
0 3 * * 0  /path/to/dashboard/backup.sh
```

Default destination: `~/Backups/claude-dashboard/` with 8-week retention. Override via `BACKUP_DEST` and `RETENTION` environment variables.

The `img/` folder is excluded from backups because it is a derived asset that can be regenerated from JSONL (run `convert_session.py --force` to rebuild). Optionally, set `SLACK_WEBHOOK_URL` to receive a one-line alert when `img/` exceeds 1 GiB (override via `IMG_ALERT_BYTES`).

### Auto-convert on a schedule

`install.sh` registers a 1-minute cron sweep. To set it up manually:

```bash
# crontab -e
* * * * * /path/to/claude-session-dashboard/cron-sweep.sh
```

Optionally export `HEALTHCHECKS_URL` to receive dead-man's-switch alerts when the sweep stops running.

## How it works

```
~/.claude/projects/         convert_session.py        active_server.py
┌──────────────────┐       ┌──────────────────┐      ┌──────────────────┐
│ session-abc.jsonl │──────▶│ session-abc.html │──────▶│  localhost:18080 │
│ session-def.jsonl │──────▶│ session-def.html │      │                  │
│ ...               │       │ index.html       │      │  /active         │
└──────────────────┘       │ search.html      │      │  /search?q=      │
                            └──────────────────┘      │  /start/<sid>    │
                                                      └──────────────────┘
```

## Limitations

- **Session control is macOS-only** (AppleScript). Viewer and search work on any OS.
- **Default bind is `127.0.0.1` (local-only)** — out of the box the server is reachable from this machine only. To reach it from other devices over your VPN, set `bind` to `0.0.0.0` (see Configuration). **⚠️ Upgrade note**: older versions bound `0.0.0.0`; if your phone or secondary machine can no longer connect after updating (connection refused), add `"bind": "0.0.0.0"` to `config.json`. **Never put the server behind a local forwarder that relays public traffic to `127.0.0.1`** (reverse proxy, Tailscale Serve, cloudflared, etc.) — even with a local bind, a forwarder relays public requests onto loopback and bypasses the IP allowlist below, so a local bind alone is not automatically safe.
- **No login authentication (but IP allowlist + CSRF guard built in)** — even when bound to `0.0.0.0`, every request's source IP is checked: only loopback and a private VPN range (default Tailscale `100.64.0.0/10`, configurable via `allow_cidr` in `config`) are allowed; everything else gets `403` (public and direct-LAN access are blocked). State-changing requests (start/stop/rename a session, etc.) are CSRF-guarded (Sec-Fetch-Site with Origin fallback). This is not login-based auth, so **never expose the port publicly** — no router port-forwarding, no Tailscale Funnel/Serve, no cloud inbound rule. Use it only inside a VPN (WireGuard, etc.). (Self-test: from a device on the same LAN but with the VPN turned off, hit the server's LAN IP and confirm you get `403`.) Keep `allow_cidr` a private VPN range — any value outside private/VPN space (e.g. `0.0.0.0/0` or a public range) is ignored and falls back to the secure default (`100.64.0.0/10`).
- **Session pages built by an older version** — the first conversion after an update rewrites them in the current format and keeps the original file next to it as `<session-id>.html.legacy`. Old sessions whose JSONL is already gone stay in the list. A page that cannot be rewritten is only kept as `.html.legacy` and is no longer listed or served.
- **CDN dependency** — markdown rendering uses CDN. Export strips CDN for offline.
- **Single-user** — personal use, not team access.
- **180-second timeout for new sessions** — When starting a new session from the dashboard, the server waits synchronously for the first prompt to complete, with a 180-second (3-minute) timeout. Start remote sessions with a simple greeting like `"hi"` first, then connect via the [claude.ai/code](https://claude.ai/code) web app to continue with your actual task.
- **OAuth token expiration** — Claude Code authenticates via an OAuth token issued by `/login`, which expires after a certain period. When it expires, all sessions will simultaneously show `401 authentication_error`, and you must run `/login` again directly on the desktop. Re-login cannot be done remotely, so physical access to the desktop is required.

## License

MIT
