#!/usr/bin/env python3
"""
Claude Code Session Dashboard Server.

Serves the session dashboard and provides APIs for session control.

- GET /              → index.html
- GET /<file>.html   → Static HTML files
- GET /active        → Active sessions (JSON)
- GET /start/<sid>   → Start session (Terminal + claude --resume)
- GET /stop/<sid>    → Stop session
- GET /new-session   → Create new session
- GET /whoami        → Machine info (JSON)
- GET /refresh       → Run convert_session.py
- GET /hidden        → Hidden sessions list
- POST /hidden-update → Save hidden sessions
- GET /rename/<sid>  → Rename session title
- GET /search?q=     → Full-text search in JSONL files

Port: 18080 (default, configurable via config.json)
Bind: 127.0.0.1 (default; CC_DASH_BIND env or "bind" in config.json — see README)
Idle-exit: off (default; CC_DASH_IDLE_EXIT_SECS env — exit after N seconds
without an allowed request, for launcher-managed lifecycles)
"""

import http.server
import ipaddress
import json
import logging
import logging.handlers
import os
import socket
import stat
import subprocess
import sys
import tempfile
import re
import shutil
import threading
import time
import urllib.parse
import urllib.request

# ─── Configuration ───

LOGS_DIR = os.path.dirname(os.path.abspath(__file__))

# One format check for the index and the server: a session page an older converter built
# (before conversation text was sanitized) is never served, even before the next sweep
# has rewritten it or when it comes back from the primary machine.
sys.path.insert(0, LOGS_DIR)
from convert_session import (  # noqa: E402
    find_projects_dir, find_session_jsonls, home_session_dir, is_current_page, is_dir_strict, is_session_page_name,
    lexists_strict, load_config, content_text, iter_jsonl_records, read_summaries_file, record_message, safe_text,
    write_atomic)

HIDDEN_PATH = os.path.join(LOGS_DIR, 'hidden_sessions.json')


def _hidden_path_checked():
    """HIDDEN_PATH, or raise when it is a symbolic link: the list is read and written only as a plain file
    in this folder (a link could point outside it, and saving would replace the link)."""
    try:
        mode = os.lstat(HIDDEN_PATH).st_mode   # one look: only "nothing there" passes without it
    except FileNotFoundError:
        return HIDDEN_PATH
    if stat.S_ISLNK(mode):
        raise ValueError('hidden_sessions.json is a symbolic link')
    return HIDDEN_PATH


def read_hidden_list():
    """The hidden-sessions list on disk; [] only when nothing is at the path. A read error, a link or a
    file that is not a JSON list raises: answering [] would let the page save a list with one entry over
    every session the user had hidden."""
    path = _hidden_path_checked()
    try:
        with open(path, 'r', encoding='utf-8') as f:
            data = json.load(f)
    except FileNotFoundError:
        if lexists_strict(path):
            raise
        return []
    if not isinstance(data, list):
        raise ValueError('hidden_sessions.json is not a JSON list')
    return data


def html_request_name(path):
    """The file a '.html' request may read, or None.

    Only search.html and '<uuid>.html' in the exact lowercase form the converter writes
    (index.html has its own route). On a case-insensitive disk '/<UUID>.HTML' or
    '/sub/../<uuid>.html' would reach the same file while missing the format check.
    """
    name = path[1:] if path.startswith('/') else path
    if name == 'search.html' or is_session_page_name(name):
        return name
    return None

# ─── Request log (rotating, 10MB × 5 = 50MB max) ───
_LOG_PATH = os.path.join(LOGS_DIR, 'active_server.log')
_logger = logging.getLogger('active_server')
_logger.setLevel(logging.INFO)

# Older versions logged the full request URL, so their lines can hold prompts, titles
# and search terms in the query string. Strip those queries from the existing log files
# once per start, before the handler opens the file (replacing a file the handler
# already holds would send new lines to the unlinked copy).
_OLD_QUERY_RE = re.compile(r'^(\S+ \S+ INFO [A-Z]+ [^?\s]*)\?\S*(?= client=)', re.M)


def _scrub_old_request_logs():
    for path in [_LOG_PATH] + [f'{_LOG_PATH}.{i}' for i in range(1, 6)]:
        try:
            with open(path, encoding='utf-8', errors='surrogateescape') as f:
                text = f.read()
        except OSError:
            continue
        clean = _OLD_QUERY_RE.sub(r'\1', text)
        if clean == text:
            continue
        tmp = None
        try:
            # mkstemp creates the copy private (0600); the log's own mode is applied once written.
            # Named under active_server.log.* so .gitignore and uninstall.sh cover a leftover.
            fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), prefix='active_server.log.scrub-')
            with os.fdopen(fd, 'w', encoding='utf-8', errors='surrogateescape') as f:
                f.write(clean)
            shutil.copymode(path, tmp)
            os.replace(tmp, path)
        except OSError:
            if tmp:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass


if not _logger.handlers:
    try:
        _scrub_old_request_logs()
    except Exception:
        pass  # Never block the server on log housekeeping.
    try:
        _h = logging.handlers.RotatingFileHandler(
            _LOG_PATH, maxBytes=10 * 1024 * 1024, backupCount=5, encoding='utf-8'
        )
        _h.setFormatter(logging.Formatter('%(asctime)s %(levelname)s %(message)s'))
        _logger.addHandler(_h)
    except Exception:
        pass  # Logging failure must not break the server.

# Polling endpoints excluded from the request log to keep it readable.
_NOISY_PATHS = ('/active', '/hidden', '/whoami')

# Default configuration
_config = {
    "port": 18080,
    "bind": "127.0.0.1",          # bind address; 0.0.0.0 for VPN/remote access (see README)
    "claude_path": os.path.expanduser("~/.local/bin/claude"),
    "remote_server_ip": "",       # Tailscale/VPN IP of the primary server (optional, for multi-machine setup)
    "proxy_target_ip": "",        # IP to proxy to (optional, for secondary machine)
    "machine_role": "auto",       # "auto", "primary", or "proxy"
    "allow_cidr": "100.64.0.0/10",  # private VPN range allowed to connect (+ loopback); default = Tailscale CGNAT
}

# Load config from file if exists (the converter's reader: a config.json that is there but
# unreadable stops the server instead of being taken for "no config")
_config.update(load_config())

PORT = _config["port"]
CLAUDE_PATH = _config["claude_path"]
PROXY_TARGET_IP = _config.get("proxy_target_ip", "")


def _resolve_bind():
    """Bind address: CC_DASH_BIND env > config.json "bind" > default 127.0.0.1.

    Empty strings fall through — an empty value must not silently become
    INADDR_ANY (socket treats '' as all interfaces). Only a full dotted-quad
    IPv4 literal is accepted (the server socket is AF_INET): shorthand like
    "0" or "127.1" would be resolved by bind() ("0" becomes 0.0.0.0!), which
    defeats the explicit opt-in for non-local binds. An invalid value exits
    with a clear error instead of silently binding a different interface."""
    value = (os.environ.get("CC_DASH_BIND") or "").strip()
    source = "CC_DASH_BIND"
    if not value:
        value = str(_config.get("bind") or "").strip()
        source = '"bind" in config.json'
    if not value:
        return "127.0.0.1"
    try:
        ipaddress.IPv4Address(value)
    except ipaddress.AddressValueError:
        msg = (f"invalid {source}={value!r}: must be a full IPv4 literal "
               f"such as 127.0.0.1 or 0.0.0.0")
        _logger.error(msg)
        raise SystemExit(msg)
    return value


BIND = _resolve_bind()


def _parse_idle_exit_secs(raw):
    """CC_DASH_IDLE_EXIT_SECS: positive int = enabled, anything else = off.

    A set-but-unusable value warns instead of failing silently, so an operator
    typo does not leave the backstop off while they believe it is on."""
    if raw is None or str(raw).strip() == '':
        return 0
    try:
        v = int(str(raw).strip())
    except ValueError:
        _logger.warning("CC_DASH_IDLE_EXIT_SECS=%r is not an integer; idle-exit disabled", raw)
        return 0
    if v <= 0:
        if str(raw).strip() != '0':  # explicit 0 = intentional off, no warning
            _logger.warning("CC_DASH_IDLE_EXIT_SECS=%r is not positive; idle-exit disabled", raw)
        return 0
    return v


IDLE_EXIT_SECS = _parse_idle_exit_secs(os.environ.get("CC_DASH_IDLE_EXIT_SECS"))

# Last allowed-request timestamp for idle-exit. Only requests that pass the IP
# allowlist count as activity — denied clients, bare TCP connects, and port
# scans must not keep an orphaned server alive (relevant for 0.0.0.0 binds).
# Plain float assignment; atomic under the GIL, no lock needed.
_last_activity = time.monotonic()


def _touch_activity():
    global _last_activity
    _last_activity = time.monotonic()


# Access control: requests are allowed only from loopback or this private VPN range.
# Default = Tailscale CGNAT (100.64.0.0/10); override via config "allow_cidr" for a
# different VPN. allow_cidr must sit inside private/VPN/loopback space — a malformed,
# wide-open (0.0.0.0/0, ::/0), or public value falls back to the secure default, so
# config can never open the allowlist to the public internet.
_PRIVATE_SUPERNETS = [
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.168.0.0/16"),
    ipaddress.ip_network("100.64.0.0/10"),   # CGNAT (Tailscale)
    ipaddress.ip_network("127.0.0.0/8"),     # loopback
    ipaddress.ip_network("fc00::/7"),        # IPv6 unique-local
    ipaddress.ip_network("::1/128"),         # IPv6 loopback
]

def _parse_allowed_net(value):
    default = ipaddress.ip_network("100.64.0.0/10")
    try:
        net = ipaddress.ip_network(value, strict=False)
    except (ValueError, TypeError):
        return default
    for sn in _PRIVATE_SUPERNETS:
        if net.version == sn.version and net.subnet_of(sn):
            return net
    _logger.warning("allow_cidr %r is not a private/VPN range; using secure default %s", value, default)
    return default

_ALLOWED_NET = _parse_allowed_net(_config.get("allow_cidr", "100.64.0.0/10"))

# Projects folder: decided per use by the converter's shared find_projects_dir() (env override → home-directory
# folder → sorted first), so the server and each converter run never disagree even if a folder appears later.
# New sessions are looked up in home_session_dir(): the server starts them with cwd=~.


def get_machine_role():
    """Determine if this server is the primary or proxy."""
    configured = _config.get("machine_role", "auto")
    if configured == "primary":
        return "primary"
    elif configured == "proxy":
        return "proxy"

    # Auto-detect: if proxy_target_ip is set and we're not that IP, we're a proxy
    if PROXY_TARGET_IP:
        try:
            result = subprocess.run(
                ['hostname', '-I'] if os.name != 'darwin' else ['ipconfig', 'getifaddr', 'en0'],
                capture_output=True, text=True, timeout=5
            )
            local_ip = result.stdout.strip().split()[0] if result.stdout.strip() else ''
            if local_ip != PROXY_TARGET_IP:
                return 'proxy'
        except Exception:
            pass

    return 'primary'


MACHINE_ROLE = get_machine_role()


# ─── HTTP Handler ───

class SessionHandler(http.server.BaseHTTPRequestHandler):
    def _log_request(self, method):
        """One-line request log; skip polling endpoints."""
        try:
            path = urllib.parse.urlparse(self.path).path
            for p in _NOISY_PATHS:
                if path == p or path.startswith(p):
                    return
            client = self.client_address[0] if self.client_address else '-'
            ua = (self.headers.get('User-Agent', '-') or '-')[:160]
            # Path only: query strings can carry prompts, titles and search terms.
            _logger.info(f'{method} {path} client={client} ua="{ua}"')
        except Exception:
            pass

    # ─── Access control ───
    # The server binds 127.0.0.1 by default (this machine only). When bound to
    # 0.0.0.0 (opt-in, for VPN/remote access) every request's source IP is checked:
    # only loopback and the configured private VPN range (default Tailscale CGNAT
    # 100.64.0.0/10) are allowed; everything else (public/LAN direct access) gets 403.
    # The allowlist also runs on loopback binds (harmless) and is the only thing that
    # keeps a 0.0.0.0 dashboard private — never expose the port publicly (no router
    # port-forward, no Tailscale Funnel/Serve, no cloud inbound rule).
    def _client_allowed(self):
        """True if the requester IP is loopback or within the allowed VPN range."""
        try:
            ip = ipaddress.ip_address(self.client_address[0])
        except (ValueError, IndexError, TypeError):
            return False
        return ip.is_loopback or ip in _ALLOWED_NET

    def _deny_forbidden(self):
        self.send_response(403)
        self.send_header('Content-Length', '0')  # be explicit for HTTP/1.1 keep-alive
        self.end_headers()

    # State-changing (side-effect) paths are CSRF-guarded; read-only paths are exempt.
    # /refresh re-runs conversion and regenerates files, so it counts as state-changing.
    _STATE_CHANGE_PATHS = ('/start/', '/stop/', '/new-session', '/rename/', '/hidden-update', '/refresh')

    def _is_state_change(self, path):
        for p in self._STATE_CHANGE_PATHS:
            if path == p or path.startswith(p):
                return True
        return False

    def _csrf_ok(self):
        """Block cross-site requests to state-changing endpoints. The IP allowlist alone
        cannot stop a malicious page loaded on an *allowed* device from triggering session
        start/stop via <img> or fetch(no-cors). Prefer Sec-Fetch-Site (allow only
        same-origin/none); fall back to Origin (reject 'null' or a host mismatch). If
        neither header is present, fail open and log it (non-browser/legacy clients).
        Modern browsers always send Sec-Fetch-Site and cannot disable it from JS, so
        browser-driven cross-site attacks are rejected; the only residual gap is a client
        that sends neither Sec-Fetch-Site nor Origin (non-browser, or a legacy webview)."""
        sfs = (self.headers.get('Sec-Fetch-Site') or '').strip().lower()
        if sfs:
            return sfs in ('same-origin', 'none')
        origin = (self.headers.get('Origin') or '').strip()
        if origin:
            if origin.lower() == 'null':
                return False
            try:
                o_netloc = urllib.parse.urlparse(origin).netloc.lower()
            except Exception:
                return False
            host = (self.headers.get('Host') or '').strip().lower()
            return bool(o_netloc) and o_netloc == host
        # Neither header present → fail open + observability log (to spot header-less clients).
        try:
            client = self.client_address[0] if self.client_address else '-'
            ua = (self.headers.get('User-Agent', '-') or '-')[:160]
            _logger.info(f'CSRF-failopen(no headers) {self.command} '
                         f'{urllib.parse.urlparse(self.path).path} client={client} ua="{ua}"')
        except Exception:
            pass
        return True

    def _deny_csrf(self):
        try:
            client = self.client_address[0] if self.client_address else '-'
            _logger.info(f'CSRF-deny {self.command} {urllib.parse.urlparse(self.path).path} '
                         f'sfs="{self.headers.get("Sec-Fetch-Site","")}" '
                         f'origin="{self.headers.get("Origin","")}" client={client}')
        except Exception:
            pass
        self.send_response(403)
        self.send_header('Content-Length', '0')
        self.end_headers()

    def end_headers(self):
        # Defense-in-depth on every response: the dashboard UI is never meant to be
        # embedded, so block framing (clickjacking). A malicious page that frames the
        # dashboard would run same-origin and could otherwise trigger state-changing
        # clicks. Harmless on JSON/error responses.
        self.send_header('X-Frame-Options', 'DENY')
        super().end_headers()

    def do_HEAD(self):
        # Gate unimplemented verbs through the same allowlist so a disallowed IP always
        # gets 403 (not the 501 a bare BaseHTTPRequestHandler would return).
        if not self._client_allowed():
            self._deny_forbidden()
            return
        _touch_activity()
        # The same-origin PWA only uses GET/POST; HEAD is not served.
        self.send_response(405)
        self.send_header('Allow', 'GET, POST')
        self.send_header('Content-Length', '0')
        self.end_headers()

    def do_OPTIONS(self):
        if not self._client_allowed():
            self._deny_forbidden()
            return
        _touch_activity()
        # No CORS, so no preflight is expected; report method not allowed.
        self.send_response(405)
        self.send_header('Allow', 'GET, POST')
        self.send_header('Content-Length', '0')
        self.end_headers()

    def do_POST(self):
        if not self._client_allowed():
            self._deny_forbidden()
            return
        _touch_activity()
        self._log_request('POST')
        path = urllib.parse.urlparse(self.path).path
        if self._is_state_change(path) and not self._csrf_ok():
            self._deny_csrf()
            return
        if path == '/hidden-update':
            content_length = int(self.headers.get('Content-Length', 0))
            body = self.rfile.read(content_length).decode()
            if MACHINE_ROLE == 'primary':
                try:
                    hidden_list = json.loads(body)
                except ValueError as e:
                    self._json_response({'status': 'error', 'message': str(e)}, 400)
                    return
                if not isinstance(hidden_list, list) or not all(isinstance(x, str) for x in hidden_list):
                    self._json_response({'status': 'error', 'message': 'expected a JSON list of session ids'}, 400)
                    return
                try:
                    # Swapped in whole: a failed write never leaves a truncated (empty) list behind.
                    write_atomic(_hidden_path_checked(), json.dumps(hidden_list))
                except (OSError, ValueError) as e:
                    self._json_response({'status': 'error', 'message': type(e).__name__}, 500)
                    return
                self._json_response({'status': 'ok'})
            else:
                self._proxy_post(f"http://{PROXY_TARGET_IP}:{PORT}/hidden-update", body)
        else:
            self.send_response(404)
            self.end_headers()

    def do_GET(self):
        if not self._client_allowed():
            self._deny_forbidden()
            return
        _touch_activity()
        self._log_request('GET')
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path

        if self._is_state_change(path) and not self._csrf_ok():
            self._deny_csrf()
            return

        if path == '/active':
            active = get_active_sessions()
            if active is None:
                self._json_response({'status': 'error', 'message': 'primary not reachable'}, 502)
            else:
                self._json_response(active)

        elif path == '/whoami':
            self._json_response({'machine': MACHINE_ROLE, 'hostname': socket.gethostname()})

        elif path.startswith('/start/'):
            sid = path[7:]
            if not is_session_page_name(sid + '.html'):   # a full session id, never part of one
                self._json_response({'error': 'invalid session id'}, 400)
                return
            result = start_session(sid)
            self._json_response(result)

        elif path.startswith('/stop/'):
            sid = path[6:]
            if not is_session_page_name(sid + '.html'):   # a full session id, never part of one
                self._json_response({'error': 'invalid session id'}, 400)
                return
            result = stop_session(sid)
            self._json_response(result)

        elif path == '/new-session':
            params = urllib.parse.parse_qs(parsed.query)
            msg = params.get('msg', ['hi'])[0]
            result = new_session(msg)
            self._json_response(result)

        elif path == '/hidden':
            if MACHINE_ROLE == 'primary':
                try:
                    hidden_list = read_hidden_list()
                except (OSError, ValueError) as e:
                    self._json_response({'status': 'error', 'message': type(e).__name__}, 500)
                else:
                    self._json_response(hidden_list)
            else:
                self._proxy_get(f"http://{PROXY_TARGET_IP}:{PORT}/hidden")

        elif path.startswith('/rename/'):
            sid = path[8:]
            params = urllib.parse.parse_qs(parsed.query)
            title = params.get('title', [''])[0]
            if sid and title:
                if MACHINE_ROLE == 'primary':
                    self._json_response(rename_session(sid, title))
                else:
                    # Longer than the primary's 30-second rename limit, so the primary's own answer
                    # (ok / partial / unknown) reaches the browser instead of a proxy timeout.
                    self._proxy_get(f"http://{PROXY_TARGET_IP}:{PORT}/rename/{sid}?title={urllib.parse.quote(title)}",
                                    timeout=35)
            else:
                self._json_response({'error': 'sid and title required'}, 400)

        elif path == '/refresh':
            if MACHINE_ROLE == 'primary':
                self._json_response(refresh_sessions())
            else:
                # Longer than the primary's 60-second conversion limit (same reason as /rename above).
                self._proxy_get(f"http://{PROXY_TARGET_IP}:{PORT}/refresh", timeout=65)

        elif path == '/' or path == '/index.html':
            self._serve_file('index.html')

        elif path.endswith('.html'):
            name = html_request_name(path)
            if name:
                self._serve_file(name)
            else:
                self.send_response(404)
                self.end_headers()

        elif path == '/sw.js':
            self._serve_file('sw.js', 'application/javascript')

        elif path == '/icon.png':
            self._serve_file('icon.png', 'image/png')

        elif path == '/search_index.json':
            self._serve_file('search_index.json', 'application/json')

        elif path == '/search':
            params = urllib.parse.parse_qs(parsed.query)
            query = params.get('q', [''])[0]
            if MACHINE_ROLE == 'primary':
                try:
                    hits = search_sessions(query)
                except (OSError, ValueError) as e:
                    # An unreadable session folder or config.json is a failure, not "0 hits"
                    _logger.warning(f'search failed: {type(e).__name__}')
                    self._json_response({'status': 'error', 'message': f'search failed ({type(e).__name__})'}, status=500)
                else:
                    self._json_response(hits)
            else:
                self._proxy_get(f"http://{PROXY_TARGET_IP}:{PORT}/search?q={urllib.parse.quote(query)}", timeout=30)

        else:
            self.send_response(404)
            self.end_headers()

    def _json_response(self, data, status=200):
        self.send_response(status)
        self.send_header('Content-Type', 'application/json')
        # No CORS header: this is a same-origin PWA; allowing any origin would let a
        # malicious page on an allowlisted device read session/search data cross-origin.
        self.end_headers()
        self.wfile.write(safe_text(json.dumps(data, ensure_ascii=False)).encode())

    def _serve_file(self, filename, content_type='text/html; charset=utf-8'):
        filepath = os.path.join(LOGS_DIR, filename)
        real = os.path.realpath(filepath)
        base = os.path.realpath(LOGS_DIR)
        # 경로 트래버설 차단: LOGS_DIR 경계 밖이면 거부 (proxy도 하지 않음)
        if real != base and not real.startswith(base + os.sep):
            self.send_response(404)
            self.end_headers()
            return
        page_gate = is_session_page_name(os.path.basename(filename))
        data = None
        if os.path.isfile(filepath):
            with open(filepath, 'rb') as f:
                data = f.read()
            if page_gate and not is_current_page(data):
                # An old-format copy is treated as missing: a secondary machine asks the
                # primary (whose answer is checked again below), the primary answers 404.
                data = None
        if data is not None:
            self.send_response(200)
            self.send_header('Content-Type', content_type)
            self.end_headers()
            self.wfile.write(data)
        elif MACHINE_ROLE != 'primary':
            self._proxy_get(f"http://{PROXY_TARGET_IP}:{PORT}/{filename}", raw=True, page_gate=page_gate)
        else:
            self.send_response(404)
            self.end_headers()

    def _proxy_get(self, url, timeout=10, raw=False, page_gate=False):
        """Proxy GET request to primary server."""
        try:
            resp = urllib.request.urlopen(url, timeout=timeout)
            data = resp.read()
            if page_gate and not is_current_page(data):
                self.send_response(404)
                self.end_headers()
                return
            content_type = resp.headers.get('Content-Type', 'application/json')
            self.send_response(200)
            self.send_header('Content-Type', content_type)
            # No CORS header (same-origin PWA; see _json_response).
            self.end_headers()
            self.wfile.write(data)
        except Exception as e:
            if raw:
                self.send_response(502)
                self.end_headers()
            else:
                self._json_response({'status': 'error', 'message': str(e)}, 502)

    def _proxy_post(self, url, body):
        """Proxy POST request to primary server."""
        try:
            req = urllib.request.Request(
                url, data=body.encode(),
                headers={'Content-Type': 'application/json'}, method='POST'
            )
            resp = urllib.request.urlopen(req, timeout=10)
            self._json_response(json.loads(resp.read().decode()))
        except Exception as e:
            self._json_response({'status': 'error', 'message': str(e)}, 502)

    def log_message(self, format, *args):
        pass


# ─── Active Session Detection ───

_active_cache = []
_cache_lock = threading.Lock()


def _ps_lines():
    """`ps aux` output lines. A ps that fails, times out or exits non-zero raises: its empty or partial
    output is not "no sessions running"."""
    result = subprocess.run(['ps', 'aux'], capture_output=True, text=True, timeout=5)
    if result.returncode != 0:
        raise RuntimeError(f'ps exited {result.returncode}')
    return result.stdout.split('\n')


def _resume_processes():
    """(pid, session id) for every running process started with '--resume <id>'. Raises when ps fails."""
    procs = []
    for line in _ps_lines():
        match = re.search(r'--resume\s+(\S+)', line)
        parts = line.split()
        if match and len(parts) > 1:
            procs.append((parts[1], match.group(1)))
    return procs


def _get_resume_sessions():
    """Extract --resume session IDs from running processes. Raises when ps fails (the cache keeps
    the last good list for the page instead of showing every session as stopped)."""
    return [sid for _, sid in _resume_processes()]


def _refresh_cache():
    """Refresh active session cache every 5 seconds (primary only)."""
    global _active_cache
    while True:
        try:
            sessions = _get_resume_sessions()
            with _cache_lock:
                _active_cache = sessions
        except Exception:
            pass
        time.sleep(5)


def get_active_sessions():
    """Return active sessions, or None when the primary machine could not be asked (the page then keeps
    what it shows instead of marking every session stopped)."""
    if MACHINE_ROLE == 'primary':
        with _cache_lock:
            return {sid: {'machine': 'primary'} for sid in _active_cache}
    else:
        try:
            resp = urllib.request.urlopen(f"http://{PROXY_TARGET_IP}:{PORT}/active", timeout=5)
            data = json.loads(resp.read().decode())
        except Exception:
            return None
        return data if isinstance(data, dict) else None


# ─── Session Start/Create (primary only) ───

# Dedupe: block duplicate /new-session calls with the same message within a short
# window. Prevents double-tap, network retry, or iOS auto-retry from spawning
# two sessions for one user intent. Only successful results are cached so
# error-then-retry still works.
_new_session_dedupe = {}  # msg -> (timestamp, result)
_DEDUPE_WINDOW_SEC = 30
_dedupe_lock = threading.Lock()


def _open_terminal(sid):
    """Open Terminal.app and run claude --resume (macOS only)."""
    cmd = f"{CLAUDE_PATH} --resume {sid} --remote-control"
    subprocess.Popen([
        'osascript', '-e',
        f'tell application "Terminal"\n'
        f'do script "{cmd}"\n'
        f'activate\n'
        f'end tell'
    ])


def start_session(sid):
    """Start a session."""
    if MACHINE_ROLE == 'primary':
        try:
            # Decide on a fresh look at the processes: the cache keeps its last good list while ps
            # fails (for the page), so a session that ended meanwhile would never be resumed. A ps
            # that fails now is an error, not "running".
            if sid in _get_resume_sessions():
                subprocess.Popen([
                    'osascript', '-e',
                    'tell application "Terminal" to activate'
                ])
                return {'status': 'ok', 'session': sid, 'action': 'already_running'}

            _open_terminal(sid)
            return {'status': 'ok', 'session': sid, 'action': 'started'}
        except Exception as e:
            return {'status': 'error', 'message': str(e)}
    else:
        try:
            url = f"http://{PROXY_TARGET_IP}:{PORT}/start/{sid}"
            resp = urllib.request.urlopen(url, timeout=30)
            result = json.loads(resp.read().decode())
            if result.get('status') == 'ok':
                subprocess.Popen(['open', 'https://claude.ai/code'])
            return result
        except Exception as e:
            return {'status': 'error', 'message': str(e)}


def new_session(msg='hi'):
    """Create a new session."""
    if MACHINE_ROLE == 'primary':
        # ── Dedupe check ──
        now = time.time()
        with _dedupe_lock:
            expired = [k for k, (ts, _) in _new_session_dedupe.items() if now - ts > _DEDUPE_WINDOW_SEC]
            for k in expired:
                _new_session_dedupe.pop(k, None)
            cached = _new_session_dedupe.get(msg)
            if cached:
                age = now - cached[0]
                _logger.info(f'new-session dedupe HIT (age={age:.1f}s) sid={cached[1].get("session","?")}')
                return cached[1]

        try:
            proj_dir = home_session_dir()   # claude -p below runs with cwd=~ — not the shown folder
            # Only "no folder yet" counts as no sessions before: if the folder cannot be read, every old
            # session would look new afterwards and the newest one would be opened as this one.
            before = set()
            if is_dir_strict(proj_dir):
                before = set(f for f in os.listdir(proj_dir) if f.endswith('.jsonl'))

            env = os.environ.copy()
            env['PATH'] = os.path.expanduser('~/.local/bin') + ':' + env.get('PATH', '')
            cli = subprocess.run(
                [CLAUDE_PATH, '-p', msg],
                capture_output=True, text=True, timeout=180,
                env=env, cwd=os.path.expanduser('~')
            )
            if cli.returncode != 0:
                return {'status': 'error', 'message': f'claude exited with {cli.returncode}'}

            sid = None
            if is_dir_strict(proj_dir):
                after = set(f for f in os.listdir(proj_dir) if f.endswith('.jsonl'))
                new_files = after - before
                if new_files:
                    newest = max(new_files, key=lambda f: os.path.getmtime(os.path.join(proj_dir, f)))
                    sid = newest[:-6]

            if not sid:
                return {'status': 'error', 'message': 'session ID not found'}

            _open_terminal(sid)
            result = {'status': 'ok', 'session': sid}
            with _dedupe_lock:
                _new_session_dedupe[msg] = (time.time(), result)
            return result
        except Exception as e:
            return {'status': 'error', 'message': str(e)}
    else:
        try:
            url = f"http://{PROXY_TARGET_IP}:{PORT}/new-session?msg={urllib.parse.quote(msg)}"
            resp = urllib.request.urlopen(url, timeout=180)
            result = json.loads(resp.read().decode())
            if result.get('status') == 'ok':
                subprocess.Popen(['open', 'https://claude.ai/code'])
            return result
        except Exception as e:
            return {'status': 'error', 'message': str(e)}


def stop_session(sid):
    """Stop a session by killing the claude process."""
    if MACHINE_ROLE == 'primary':
        try:
            # Only processes resumed with exactly this id (the same parsing as the active list).
            pids = [pid for pid, running in _resume_processes() if running == sid]
            failed = []
            for pid in pids:   # try every one, then report: one failure must not leave the others running
                try:
                    res = subprocess.run(['kill', pid], capture_output=True, timeout=5)
                except Exception as e:
                    failed.append(f'kill {pid}: {type(e).__name__}')
                    continue
                if res.returncode != 0:
                    failed.append(f'kill {pid} exited {res.returncode}')
            if failed:
                # A process may still be running: never report it stopped.
                return {'status': 'error', 'message': '; '.join(failed)}
            if pids:
                return {'status': 'ok', 'session': sid, 'action': 'stopped'}
            else:
                return {'status': 'ok', 'session': sid, 'action': 'not_found'}
        except Exception as e:
            return {'status': 'error', 'message': str(e)}
    else:
        try:
            url = f"http://{PROXY_TARGET_IP}:{PORT}/stop/{sid}"
            resp = urllib.request.urlopen(url, timeout=10)
            return json.loads(resp.read().decode())
        except Exception as e:
            return {'status': 'error', 'message': str(e)}


def search_sessions(query):
    """Full-text search in JSONL session files."""
    if not query or len(query) < 2:
        return []

    results = []
    proj_dir = find_projects_dir()

    query_lower = query.lower()
    # Same rule as the converter: only a missing cache is empty (an unreadable one fails the search).
    summaries = read_summaries_file(os.path.join(LOGS_DIR, 'summaries.json'))

    from datetime import datetime, timezone, timedelta
    KST = timezone(timedelta(hours=9))

    # Same file set as the converter (subfolders too) — find_session_jsonls is shared
    for filepath in find_session_jsonls(proj_dir):
        sid = os.path.basename(filepath)[:-6]

        try:
            count = 0
            snippet = ''
            msg_count = 0
            first_ts = None
            last_ts = None

            # Same reading rule as the converter: a damaged line drops only itself.
            for obj in iter_jsonl_records(filepath):
                ts = obj.get('timestamp', '')
                if ts:
                    try:
                        dt = datetime.fromisoformat(ts.replace('Z', '+00:00')).astimezone(KST)
                        if first_ts is None:
                            first_ts = dt
                        last_ts = dt
                    except (ValueError, AttributeError):
                        pass

                message = record_message(obj)
                role = message.get('role', '')
                if role in ('human', 'user', 'assistant'):
                    msg_count += 1

                # Same text rule as the converter's summary: a block whose text is not a
                # string is left out instead of dropping the whole session from the results.
                content = content_text(message.get('content', ''))
                if content is None:
                    continue
                content_lower = content.lower()
                idx = content_lower.find(query_lower)
                if idx != -1:
                    count += 1
                    if not snippet:
                        start = max(0, idx - 60)
                        end = min(len(content), idx + len(query) + 60)
                        snippet = content[start:end]
                        if start > 0:
                            snippet = '...' + snippet
                        if end < len(content):
                            snippet += '...'

            if count > 0:
                cached = summaries.get(sid, {})
                title = cached.get('title', sid[:8]) if isinstance(cached, dict) else cached

                start_date = first_ts.strftime('%Y-%m-%d %H:%M') if first_ts else ''
                end_date = last_ts.strftime('%Y-%m-%d %H:%M') if last_ts else ''

                duration = ''
                if first_ts and last_ts:
                    td = last_ts - first_ts
                    total_s = int(td.total_seconds())
                    if total_s < 60:
                        duration = f'{total_s}s'
                    elif total_s < 3600:
                        duration = f'{total_s // 60}m'
                    elif total_s < 86400:
                        h = total_s // 3600
                        m = (total_s % 3600) // 60
                        duration = f'{h}h {m}m' if m else f'{h}h'
                    else:
                        duration = f'{total_s // 86400}d'

                results.append({
                    'id': sid,
                    'title': title,
                    'start_date': start_date,
                    'end_date': end_date,
                    'duration': duration,
                    'msg_count': msg_count,
                    'count': count,
                    'snippet': snippet
                })
        except FileNotFoundError:
            continue   # the session was deleted while searching
        except OSError:
            raise      # an unreadable session is a failed search (HTTP 500), not fewer hits
        except Exception:
            continue

    results.sort(key=lambda x: x['count'], reverse=True)
    return results


def rename_session(sid, title):
    """Rename a session title (primary only)."""
    try:
        convert_script = os.path.join(LOGS_DIR, 'convert_session.py')
        result = subprocess.run(
            ['python3', convert_script, '--rename', sid, title],
            capture_output=True, text=True, timeout=30
        )
        if result.returncode == 3:
            # The title is saved in summaries.json; the page, or the list of the other pages,
            # could not be fully rebuilt now (convert_session.py prints which).
            return {'status': 'partial', 'session': sid, 'title': title,
                    'message': 'title saved; the page or the session list could not be fully updated'}
        if result.returncode != 0:
            return {'status': 'error', 'message': f'rename failed (exit {result.returncode})'}
        return {'status': 'ok', 'session': sid, 'title': title}
    except subprocess.TimeoutExpired:
        # Killed mid-run: the title may or may not have been saved (the page shows the new
        # title from this browser's storage either way, so a reload cannot tell).
        return {'status': 'unknown', 'message': 'rename timed out; whether the title was saved is unknown'}
    except Exception as e:
        return {'status': 'error', 'message': str(e)}


def refresh_sessions():
    """Run convert_session.py to regenerate HTML (primary only)."""
    try:
        convert_script = os.path.join(LOGS_DIR, 'convert_session.py')
        result = subprocess.run(
            ['python3', convert_script],
            capture_output=True, text=True, timeout=60
        )
        output = result.stdout + result.stderr
        # 3 = some sessions failed but the rest and the index were rebuilt.
        status = 'ok' if result.returncode == 0 else ('partial' if result.returncode == 3 else 'error')
        return {'status': status, 'exit': result.returncode, 'output': output.strip()[-200:]}
    except Exception as e:
        return {'status': 'error', 'message': str(e)}


# ─── Idle-exit watchdog ───

def _idle_exit_watchdog(server):
    """Shut the server down after IDLE_EXIT_SECS without an allowed request.

    Backstop for launcher-managed lifecycles (launcher starts the server, opens a
    browser window, and kills the server when the window closes — if that kill is
    ever missed, this reclaims the orphaned process). Runs off the serve_forever
    thread, so calling server.shutdown() here is safe."""
    while True:
        time.sleep(5)
        idle = time.monotonic() - _last_activity
        if idle >= IDLE_EXIT_SECS:
            msg = (f'idle-exit: no allowed request for {int(idle)}s '
                   f'(CC_DASH_IDLE_EXIT_SECS={IDLE_EXIT_SECS}); shutting down')
            _logger.info(msg)
            print(msg, flush=True)
            server.shutdown()
            return


# ─── Main ───

if __name__ == '__main__':
    print(f"Machine role: {MACHINE_ROLE}")
    print(f"Projects dir: {find_projects_dir()}")

    if MACHINE_ROLE == 'primary':
        t = threading.Thread(target=_refresh_cache, daemon=True)
        t.start()
        time.sleep(1)

    class ThreadingServer(http.server.ThreadingHTTPServer):
        daemon_threads = True
    server = ThreadingServer((BIND, PORT), SessionHandler)
    print(f'Session server on http://{BIND}:{PORT}/')
    if ipaddress.ip_address(BIND).is_loopback:  # BIND is a validated IPv4 literal
        print('Bound to loopback: reachable from this machine only. For VPN/remote '
              'access set CC_DASH_BIND=0.0.0.0 (or "bind" in config.json) — the IP '
              'allowlist still applies.')
    if IDLE_EXIT_SECS:
        if IDLE_EXIT_SECS < 300:
            warn = (f'CC_DASH_IDLE_EXIT_SECS={IDLE_EXIT_SECS} is low; long requests '
                    f'(/refresh up to 60s, /new-session up to 180s) may be cut off '
                    f'mid-flight. 300 or more is recommended.')
            _logger.warning(warn)
            print(f'WARNING: {warn}')
        print(f'Idle-exit: exits after {IDLE_EXIT_SECS}s without an allowed request.')
        threading.Thread(target=_idle_exit_watchdog, args=(server,), daemon=True).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
