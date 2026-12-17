#!/usr/bin/env python3
"""
Convert Claude Code JSONL session logs to browseable HTML pages.

Usage:
  python3 convert_session.py                    # Convert all sessions (incremental)
  python3 convert_session.py <session_id>       # Convert specific session
  python3 convert_session.py --force            # Force reconvert all sessions
  python3 convert_session.py --rename <sid> "New Title"  # Rename session title
"""

import json
import sys
import os
import re
import fcntl
import filecmp
import shutil
import stat
import tempfile
import html
import hashlib
import base64
import http.client
import urllib.request
import urllib.error
from datetime import datetime, timezone, timedelta
from pathlib import Path

# ─── Configuration ───

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
OUTPUT_DIR = os.environ.get("CLAUDE_DASHBOARD_DIR", SCRIPT_DIR)
SUMMARIES_PATH = os.path.join(OUTPUT_DIR, "summaries.json")
# Held only while save_summaries() reads the file and swaps in the merged copy
# (milliseconds), so a sweep and a /rename never merge from the same old file.
SUMMARIES_LOCK_PATH = os.path.join(OUTPUT_DIR, ".summaries.lock")

def home_session_dir():
    """The folder Claude Code writes for sessions started in the home directory (it names a session folder
    by replacing every non-alphanumeric character of the working path with '-'). The server starts new
    sessions with cwd=~, so it looks for the new session here whatever folder is being shown."""
    return os.path.join(os.path.expanduser("~/.claude/projects"),
                        re.sub(r"[^A-Za-z0-9]", "-", os.path.expanduser("~")))


CONFIG_PATH = os.path.join(SCRIPT_DIR, "config.json")


def lexists_strict(path):
    """Whether anything (a dangling link included) is at path. Only "nothing there" is False: a permission
    or I/O error is raised. os.path.lexists() says False for those too."""
    try:
        os.lstat(path)
    except FileNotFoundError:
        return False
    return True


def load_config():
    """config.json next to this script as a dict ({} only when nothing is at that path). Anything else that
    cannot be read as a JSON object raises (a dangling link, a folder, no permission, bad JSON): a sweep
    that quietly fell back to the default folder would show different sessions than the server."""
    if not lexists_strict(CONFIG_PATH):
        return {}   # only "nothing there"; a permission or I/O error is raised, not taken for no config
    with open(CONFIG_PATH, 'r', encoding='utf-8') as f:
        cfg = json.load(f)
    if not isinstance(cfg, dict):
        raise ValueError(f"{CONFIG_PATH} is not a JSON object")
    return cfg


def configured_projects_dir():
    """"projects_dir" from config.json (absolute, '~' expanded), or None when it is not set.
    install.sh writes it when CLAUDE_PROJECTS_DIR is set at install time, so cron and the LaunchAgent,
    which do not get that variable, read the same folder."""
    value = load_config().get("projects_dir")
    if value in (None, ""):
        return None
    if not isinstance(value, str):
        raise ValueError(f'"projects_dir" in {CONFIG_PATH} must be a string')
    path = os.path.expanduser(value)
    if not os.path.isabs(path):
        raise ValueError(f'"projects_dir" in {CONFIG_PATH} must be an absolute path: {value}')
    return path


def designated_projects_dir():
    """The folder the user chose — CLAUDE_PROJECTS_DIR env, then "projects_dir" in config.json — or None.
    find_session_jsonls treats a missing chosen folder as an error, not as "no sessions yet"."""
    return os.environ.get("CLAUDE_PROJECTS_DIR") or configured_projects_dir()


def is_dir_strict(path):
    """Like os.path.isdir, but only "nothing at this path" is False: a permission or I/O error on the way
    is raised. os.path.isdir also says False when ~/.claude cannot be read, and the default folder would
    then pass for a fresh install with no sessions (cron ok, search 0 hits)."""
    try:
        return stat.S_ISDIR(os.stat(path).st_mode)
    except FileNotFoundError:
        return False


def find_projects_dir():
    """The one project folder both this converter and active_server.py read (shared so they never disagree).

    Order: CLAUDE_PROJECTS_DIR env → "projects_dir" in config.json → home_session_dir() → the first '-'
    folder in sorted order (old behaviour, kept as a fallback) → the projects root itself. Decided again on
    every call, so a home folder that appears later is picked up by both processes alike (the server calls
    this per request). Sessions started in other folders are not included; point CLAUDE_PROJECTS_DIR (or
    "projects_dir") at one to show it instead.
    """
    designated = designated_projects_dir()
    if designated:
        return designated
    base = os.path.expanduser("~/.claude/projects")
    home = home_session_dir()
    if is_dir_strict(home):
        return home
    if lexists_strict(home):
        # Something is at the home folder's path but it is not a folder (a dangling link, a file): that is
        # the folder the sessions belong in, so fail instead of quietly showing another '-' folder.
        raise NotADirectoryError(f"home session folder is not a readable folder: {home}")
    if is_dir_strict(base):
        for entry in sorted(os.listdir(base)):
            full = os.path.join(base, entry)
            if entry.startswith("-") and is_dir_strict(full):
                return full
    return base

PROJECTS_DIR = find_projects_dir()

# Timezone: override with CLAUDE_DASHBOARD_TZ env var (e.g., "9" for KST, "-5" for EST)
_tz_offset = int(os.environ.get("CLAUDE_DASHBOARD_TZ", "9"))
LOCAL_TZ = timezone(timedelta(hours=_tz_offset))

# ─── Language / i18n ───

# Load lang from config.json if exists, else env var, else "ko"
def _get_lang():
    try:
        lang = load_config().get("lang")
        if lang:
            return lang
    except Exception:
        pass
    return os.environ.get("CLAUDE_DASHBOARD_LANG", "ko")

LANG = _get_lang()

STRINGS = {
    "ko": {
        # Session detail page
        "edit_btn": "수정",
        "back_to_list": "&larr; 전체 목록",
        "search_link": "검색",
        "export_link": "내보내기",
        "resume_btn": "활성",
        "hide_btn": "숨기기",
        "unhide_btn": "숨기기 해제",
        "copied": "복사됨!",
        "active_label": "활성",
        "edited_badge": "(수정됨)",
        "starting": "시작 중...",
        "active_state": "활성됨",
        "failed": "실패",
        "failed_start": "세션 시작 실패: ",
        "cannot_connect": "서버에 연결할 수 없습니다.",
        "hidden_failed": "숨김 목록을 읽거나 저장하지 못했습니다. 잠시 뒤 다시 시도하세요.",
        "subagent_title": "서브에이전트 세션 (resume 불가)",
        # Time ago
        "just_now": "방금 전",
        "seconds_ago": "초 전",
        "minutes_ago": "분 전",
        "hours_ago": "시간 전",
        "days_ago": "일 전",
        "months_ago": "개월 전",
        "years_ago": "년 전",
        # Index page
        "dashboard_title": "Claude Code 대화 기록",
        "sessions_count": "개 세션",
        "search_placeholder": "대화 내용 검색...",
        "search_btn": "검색",
        "active_only": "활성 세션만 보기",
        "show_hidden": "숨긴 세션 보기",
        "col_session": "대화",
        "col_id": "ID",
        "col_control": "조작",
        "col_last_active": "마지막 대화",
        "col_start": "시작",
        "col_end": "종료",
        "col_duration": "지속",
        "col_messages": "메시지",
        "new_session_placeholder": "새 세션을 시작할 메시지를 입력하세요... (Cmd+Enter로 전송)",
        "new_session_btn": "+ 새 세션",
        "empty_title": "아직 표시할 세션이 없습니다",
        "empty_hint": "Claude Code로 세션을 진행한 뒤 새로고침하세요.",
        "empty_refresh": "새로고침",
        "damaged_lines": "이 대화 기록에서 읽을 수 없는 행 {n}개를 건너뛰었습니다.",
        "creating": "생성 중",
        "session_started": "세션 시작됨!",
        "enter_message": "시작 메시지를 입력하세요.",
        "click_to_copy": "클릭하여 복사",
        "resume_label": "활성",
        "stop_btn": "중지",
        "stop_confirm": "이 세션을 중지할까요?",
        "stopping": "중지 중...",
        "stopped": "중지됨",
        "stop_failed": "중지 실패: ",
        "start_failed": "세션 시작 실패: ",
        "pull_to_refresh": "당겨서 새로고침",
        "release_to_refresh": "놓으면 새로고침",
        "refreshing": "갱신 중...",
        "done": "완료",
        # Search page
        "search_title": "대화 검색 - Claude Code",
        "search_heading": "대화 검색",
        "all_sessions_link": "&larr; 전체 목록",
        "search_input_placeholder": "검색어를 입력하세요 (2자 이상)...",
        "search_status_default": "검색어를 입력하세요 (2자 이상)",
        "searching": "검색 중...",
        "matches_format": "개 세션에서 {total}건 발견",
        "search_col_session": "대화",
        "search_col_start": "시작",
        "search_col_end": "종료",
        "search_col_duration": "지속",
        "search_col_messages": "메시지",
        "search_col_matches": "매칭",
        "search_failed": "검색 실패 - 서버에 연결할 수 없습니다",
        # Duration units
        "dur_s": "초", "dur_m": "분", "dur_h": "시간", "dur_d": "일",
        "dur_w": "주", "dur_mo": "개월", "dur_y": "년",
    },
    "en": {
        "edit_btn": "Edit",
        "back_to_list": "&larr; All sessions",
        "search_link": "Search",
        "export_link": "Export",
        "resume_btn": "Resume",
        "hide_btn": "Hide",
        "unhide_btn": "Unhide",
        "copied": "Copied!",
        "active_label": "Active",
        "edited_badge": "(edited)",
        "starting": "Starting...",
        "active_state": "Active",
        "failed": "Failed",
        "failed_start": "Failed to start session: ",
        "cannot_connect": "Cannot connect to server.",
        "hidden_failed": "Could not read or save the hidden list. Try again in a moment.",
        "subagent_title": "Sub-agent session (cannot resume)",
        "just_now": "just now",
        "seconds_ago": "s ago",
        "minutes_ago": "m ago",
        "hours_ago": "h ago",
        "days_ago": "d ago",
        "months_ago": "mo ago",
        "years_ago": "y ago",
        "dashboard_title": "Claude Code Session Dashboard",
        "sessions_count": " sessions",
        "search_placeholder": "Search conversations...",
        "search_btn": "Search",
        "active_only": "Active sessions only",
        "show_hidden": "Show hidden sessions",
        "col_session": "Session",
        "col_id": "ID",
        "col_control": "Control",
        "col_last_active": "Last active",
        "col_start": "Start",
        "col_end": "End",
        "col_duration": "Duration",
        "col_messages": "Messages",
        "new_session_placeholder": "Type a message to start a new session... (Cmd+Enter to send)",
        "new_session_btn": "+ New Session",
        "empty_title": "No sessions to show yet",
        "empty_hint": "Start a session in Claude Code, then refresh.",
        "empty_refresh": "Refresh",
        "damaged_lines": "Skipped {n} unreadable line(s) in this session log.",
        "creating": "Creating",
        "session_started": "Session started!",
        "enter_message": "Please enter a message.",
        "click_to_copy": "Click to copy",
        "resume_label": "Resume",
        "stop_btn": "Stop",
        "stop_confirm": "Stop this session?",
        "stopping": "Stopping...",
        "stopped": "Stopped",
        "stop_failed": "Stop failed: ",
        "start_failed": "Start failed: ",
        "pull_to_refresh": "Pull to refresh",
        "release_to_refresh": "Release to refresh",
        "refreshing": "Refreshing...",
        "done": "Done",
        "search_title": "Search - Claude Code Sessions",
        "search_heading": "Search Sessions",
        "all_sessions_link": "&larr; All sessions",
        "search_input_placeholder": "Enter search query (min 2 chars)...",
        "search_status_default": "Enter a search query (2+ characters)",
        "searching": "Searching...",
        "matches_format": " matches in {sessions} sessions",
        "search_col_session": "Session",
        "search_col_start": "Start",
        "search_col_end": "End",
        "search_col_duration": "Duration",
        "search_col_messages": "Messages",
        "search_col_matches": "Matches",
        "search_failed": "Search failed - cannot connect to server",
        "dur_s": "s", "dur_m": "m", "dur_h": "h", "dur_d": "d",
        "dur_w": "w", "dur_mo": "mo", "dur_y": "y",
    }
}

def t(key):
    """Get translated string."""
    return STRINGS.get(LANG, STRINGS["ko"]).get(key, STRINGS["ko"].get(key, key))


def localize_html(html_str):
    """Replace Korean UI strings with target language if LANG != 'ko'."""
    if LANG == "ko":
        return html_str
    # Map of Korean strings -> target language strings
    replacements = [
        # Session detail page
        ('>수정</button>', f'>{t("edit_btn")}</button>'),
        ('&larr; 전체 목록', t("back_to_list")),
        ('>검색</a>', f'>{t("search_link")}</a>'),
        ('>내보내기</a>', f'>{t("export_link")}</a>'),
        ('>활성</button>', f'>{t("resume_btn")}</button>'),
        ('>숨기기</button>', f'>{t("hide_btn")}</button>'),
        ("'복사됨!'", f"'{t('copied')}'"),
        ("'Copied!'", f"'{t('copied')}'"),
        ("방금 전", t("just_now")),
        ("초 전", t("seconds_ago")),
        ("분 전", t("minutes_ago")),
        ("시간 전", t("hours_ago")),
        ("일 전", t("days_ago")),
        ("개월 전", t("months_ago")),
        ("년 전", t("years_ago")),
        ("'>활성</span>'", f"'>{t('active_label')}</span>'"),
        ("활성됨", t("active_state")),
        ("'(수정됨)'", f"'({t('edited_badge')})'"),
        ("'(edited)'", f"'({t('edited_badge')})'"),
        ("' (수정됨)'", f"' ({t('edited_badge')})'"),
        ("' (edited)'", f"' ({t('edited_badge')})'"),
        ("'시작 중...'", f"'{t('starting')}'"),
        ("'실패'", f"'{t('failed')}'"),
        ("'세션 시작 실패: '", f"'{t('failed_start')}'"),
        ("'서버에 연결할 수 없습니다.'", f"'{t('cannot_connect')}'"),
        ("서브에이전트 세션 (resume 불가)", t("subagent_title")),
        ("'숨기기 해제'", f"'{t('unhide_btn')}'"),
        ("'숨김 목록을 읽거나 저장하지 못했습니다. 잠시 뒤 다시 시도하세요.'", f"'{t('hidden_failed')}'"),
        ("'숨기기'", f"'{t('hide_btn')}'"),
        # Index page
        (">Claude Code 대화 기록</", f">{t('dashboard_title')}</"),
        ("개 세션</div>", f"{t('sessions_count')}</div>"),
        ('placeholder="대화 내용 검색..."', f'placeholder="{t("search_placeholder")}"'),
        (">검색</button>", f">{t('search_btn')}</button>"),
        ("> 활성 세션만 보기", f"> {t('active_only')}"),
        ("> 숨긴 세션 보기", f"> {t('show_hidden')}"),
        (">대화</th>", f">{t('col_session')}</th>"),
        (">ID</th>", f">{t('col_id')}</th>"),
        (">조작</th>", f">{t('col_control')}</th>"),
        (">마지막 대화<", f">{t('col_last_active')}<"),
        (">시작<", f">{t('col_start')}<"),
        (">종료<", f">{t('col_end')}<"),
        (">지속<", f">{t('col_duration')}<"),
        (">메시지<", f">{t('col_messages')}<"),
        ('placeholder="새 세션을 시작할 메시지를 입력하세요... (Cmd+Enter로 전송)"',
         f'placeholder="{t("new_session_placeholder")}"'),
        (">+ 새 세션</button>", f">{t('new_session_btn')}</button>"),
        ("'생성 중'", f"'{t('creating')}'"),
        ("'세션 시작됨!'", f"'{t('session_started')}'"),
        ("'+ 새 세션'", f"'{t('new_session_btn')}'"),
        ("'시작 메시지를 입력하세요.'", f"'{t('enter_message')}'"),
        ("'클릭하여 복사'", f"'{t('click_to_copy')}'"),
        ("'활성'", f"'{t('resume_label')}'"),
        ("'중지'", f"'{t('stop_btn')}'"),
        ("'이 세션을 중지할까요?'", f"'{t('stop_confirm')}'"),
        ("'중지 중...'", f"'{t('stopping')}'"),
        ("'중지됨'", f"'{t('stopped')}'"),
        ("'중지 실패: '", f"'{t('stop_failed')}'"),
        ("'당겨서 새로고침'", f"'{t('pull_to_refresh')}'"),
        ("'놓으면 새로고침'", f"'{t('release_to_refresh')}'"),
        ("'갱신 중...'", f"'{t('refreshing')}'"),
        ("'완료'", f"'{t('done')}'"),
        # Search page
        (">대화 검색 - Claude Code</title>", f">{t('search_title')}</title>"),
        (">대화 검색</h1>", f">{t('search_heading')}</h1>"),
        ('placeholder="검색어를 입력하세요 (2자 이상)..."',
         f'placeholder="{t("search_input_placeholder")}"'),
        ("'검색어를 입력하세요 (2자 이상)'", f"'{t('search_status_default')}'"),
        ("'검색 중...'", f"'{t('searching')}'"),
        ("'검색 실패 - 서버에 연결할 수 없습니다'", f"'{t('search_failed')}'"),
        (">대화</th>", f">{t('search_col_session')}</th>"),
        (">매칭</th>", f">{t('search_col_matches')}</th>"),
    ]
    for old, new in replacements:
        html_str = html_str.replace(old, new)
    return html_str


def _js_time_ago_func():
    """Generate the timeAgo JS function for the current language."""
    return f"""function timeAgo(date) {{
    var now = new Date();
    var seconds = Math.floor((now - date) / 1000);
    if (seconds < 0) return '{t("just_now")}';
    if (seconds < 60) return seconds + '{t("seconds_ago")}';
    var minutes = Math.floor(seconds / 60);
    if (minutes < 60) return minutes + '{t("minutes_ago")}';
    var hours = Math.floor(minutes / 60);
    if (hours < 24) return hours + '{t("hours_ago")}';
    var days = Math.floor(hours / 24);
    if (days < 30) return days + '{t("days_ago")}';
    var months = Math.floor(days / 30);
    if (months < 12) return months + '{t("months_ago")}';
    var years = Math.floor(days / 365);
    return years + '{t("years_ago")}';
  }}"""


def to_local(dt):
    """Convert datetime to local timezone."""
    return dt.astimezone(LOCAL_TZ)


def format_duration(td):
    """Convert timedelta to human-readable string."""
    total_seconds = int(td.total_seconds())
    if total_seconds < 0:
        return f"0{t('dur_s')}"
    if total_seconds < 60:
        return f"{total_seconds}{t('dur_s')}"
    total_minutes = total_seconds // 60
    if total_minutes < 60:
        return f"{total_minutes}{t('dur_m')}"
    hours = total_minutes // 60
    minutes = total_minutes % 60
    if hours < 24:
        if minutes == 0:
            return f"{hours}{t('dur_h')}"
        return f"{hours}{t('dur_h')} {minutes}{t('dur_m')}"
    days = hours // 24
    if days < 7:
        return f"{days}{t('dur_d')}"
    weeks = days // 7
    if days < 30:
        return f"{weeks}{t('dur_w')}"
    months = days // 30
    if months < 12:
        return f"{months}{t('dur_mo')}"
    years = days // 365
    remaining_months = (days - years * 365) // 30
    if remaining_months == 0:
        return f"{years}{t('dur_y')}"
    return f"{years}{t('dur_y')} {remaining_months}{t('dur_mo')}"


_LONE_SURROGATE_RE = re.compile('[\ud800-\udfff]')


def safe_text(text):
    """text with every lone surrogate replaced by U+FFFD.

    A JSONL line can hold half of an emoji as a JSON escape ("\\ud83d" when a
    message was cut between the two halves). json.loads keeps it as a character
    that cannot be encoded as UTF-8, so it is replaced where text leaves as UTF-8
    (files, page text, the summary request, server answers), not when reading:
    reading keeps the record as it is.
    """
    return _LONE_SURROGATE_RE.sub('\ufffd', text)


def write_atomic(path, text, before_replace=None):
    """Write text to path through a temp file in the same folder and swap it in.

    Readers (the server, a browser, the next sweep) never see a half-written file.
    The temp name is unique per run because cron, /refresh and /rename can write
    the same file at the same time. before_replace(path) runs just before the swap.
    The temp name keeps the extension before '.tmp' ('.index.<random>.html.tmp',
    '.summaries.<random>.json.tmp') so .gitignore and uninstall.sh cover a leftover one.
    """
    stem, ext = os.path.splitext(os.path.basename(path))
    fd, tmp_path = tempfile.mkstemp(dir=os.path.dirname(path) or '.',
                                    prefix=f'.{stem}.', suffix=f'{ext}.tmp')
    try:
        with os.fdopen(fd, 'w', encoding='utf-8', newline='\n') as f:
            f.write(safe_text(text))
        # mkstemp creates 0600; give the file the mode a plain open() would have:
        # keep an existing file's mode, otherwise 0666 minus the umask (a user
        # with umask 077 keeps conversation pages private).
        try:
            mode = os.stat(path).st_mode & 0o777
        except FileNotFoundError:
            current_umask = os.umask(0)
            os.umask(current_umask)
            mode = 0o666 & ~current_umask
        os.chmod(tmp_path, mode)
        if before_replace:
            before_replace(path)
        os.replace(tmp_path, path)
    finally:
        if os.path.exists(tmp_path):
            os.unlink(tmp_path)


# What load_summaries() read, so save_summaries() writes back only the entries this
# run changed (a sweep runs for up to a minute; a /rename may save in the meantime).
_summaries_loaded = {}


def read_summaries_file(path):
    """The summaries cache on disk; {} only when nothing is at the path. Any other error is raised:
    os.path.exists() also says False when the file cannot be read, and an empty cache saved over it would
    drop every manual title. A dangling link is not "no cache" either (saving would replace the link), and
    a file whose top level is not an object is damaged (ValueError). Shared with active_server.py."""
    try:
        with open(path, 'r', encoding='utf-8') as f:
            data = json.load(f)
    except FileNotFoundError:
        if lexists_strict(path):
            raise
        return {}
    if not isinstance(data, dict):
        raise ValueError(f"summaries cache is not a JSON object: {path}")
    return data


def load_summaries():
    """Load cached summaries."""
    global _summaries_loaded
    data = read_summaries_file(SUMMARIES_PATH)
    _summaries_loaded = json.loads(json.dumps(data))
    return data


def save_summaries(summaries):
    """Save summaries cache: this run's changes on top of the file as it is now.

    Entries this run did not change keep the file's current value, so a title the
    user set with --rename while a sweep was running is not overwritten by the
    sweep's older copy. If both changed the same entry, a manual title on file wins
    over an automatic one from this run.

    A run that changed nothing does not write. Otherwise reading the file, merging
    and swapping it in happen under a short lock (not the whole conversion, so a
    /rename waits milliseconds at most, well inside its 30-second limit).
    """
    global _summaries_loaded
    if summaries == _summaries_loaded:
        return
    lock_fd = os.open(SUMMARIES_LOCK_PATH, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX)
        current = read_summaries_file(SUMMARIES_PATH)
        merged = dict(current)
        for sid, value in summaries.items():
            if _summaries_loaded.get(sid) == value:
                continue  # unchanged here: keep whatever is on file
            on_file = current.get(sid)
            if (on_file != _summaries_loaded.get(sid) and isinstance(on_file, dict)
                    and on_file.get('manual')
                    and not (isinstance(value, dict) and value.get('manual'))):
                continue  # renamed meanwhile: the manual title wins
            merged[sid] = value
        write_atomic(SUMMARIES_PATH, json.dumps(merged, ensure_ascii=False, indent=2))
    finally:
        os.close(lock_fd)  # closing releases the lock
    _summaries_loaded = json.loads(json.dumps(merged))
    summaries.clear()
    summaries.update(merged)


def iter_jsonl_records(jsonl_path, stats=None):
    """Yield the JSON objects of a session JSONL, one per line.

    The single reading rule for the converter, the summary extract, the message
    count and the server search. The file is read as bytes and split on b'\\n'
    only, so a U+2028 inside a record never splits it. A line that ends with
    b'\\n' and is not valid UTF-8 JSON holding an object is damaged: it is
    skipped and counted in stats['damaged']. The last piece without b'\\n' is
    still being written: it is used if it reads, otherwise skipped without
    counting (the recorded file size makes the next sweep convert it again).
    """
    with open(jsonl_path, 'rb') as f:
        for raw in f:
            complete = raw.endswith(b'\n')
            line = raw.strip()
            if not line:
                continue
            try:
                obj = json.loads(line.decode('utf-8'))
            except (ValueError, RecursionError):  # bad UTF-8, bad JSON, nesting too deep
                obj = None
            if not isinstance(obj, dict):
                if complete and stats is not None:
                    stats['damaged'] = stats.get('damaged', 0) + 1
                continue
            yield obj


def record_message(obj):
    """The record's message as a dict ({} when missing or not an object)."""
    message = obj.get('message')
    return message if isinstance(message, dict) else {}


def content_text(content):
    """A message's content as plain text for the summary and the server search: the
    string itself, or its text blocks joined with spaces (blocks whose text is not a
    string are left out). None when the content is neither a string nor a list."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return ' '.join(
            b['text'] for b in content
            if isinstance(b, dict) and b.get('type') == 'text' and isinstance(b.get('text'), str)
        )
    return None


def extract_conversation_text(jsonl_path, max_chars=4000):
    """Extract conversation text from JSONL (for summarization)."""
    user_texts = []
    assistant_texts = []
    user_total = 0
    assistant_total = 0
    for obj in iter_jsonl_records(jsonl_path):
        message = record_message(obj)
        role = message.get('role', '')
        text = content_text(message.get('content', ''))
        if text is None:
            continue
        text = re.sub(r'<system-reminder>.*?</system-reminder>', '', text, flags=re.DOTALL).strip()
        if not text:
            continue
        if role in ('human', 'user'):
            if user_total < 2500:
                user_texts.append(f"User: {text}\n")
                user_total += len(text)
        elif role == 'assistant':
            if assistant_total < 1500:
                assistant_texts.append(f"Claude: {text}\n")
                assistant_total += len(text)
    if not user_texts and not assistant_texts:
        # Nothing to summarize (e.g. a session of tool calls only): no API call for an empty conversation.
        return ''
    combined = ''.join(user_texts) + '\n---\n' + ''.join(assistant_texts)
    return combined[:max_chars]


def summarize_session_api(conversation_text):
    """Call Anthropic API to generate a session title summary."""
    api_key = os.environ.get('ANTHROPIC_API_KEY', '')
    if not api_key:
        return None

    body = json.dumps({
        "model": "claude-haiku-4-5-20251001",
        "max_tokens": 100,
        "messages": [{
            "role": "user",
            "content": (
                "Below is a conversation between a user and Claude.\n"
                "Summarize what the user was trying to accomplish in one line (under 40 characters).\n"
                "Focus on the user's intent, not Claude's response. Output only the summary.\n\n"
                'Good: "Build PubMed paper weekly digest pipeline"\n'
                'Good: "Set up Naver cafe keyword monitoring"\n'
                'Bad: "Yes, I understand. Let me proceed."\n\n'
                f"---\n{safe_text(conversation_text)}"
            )
        }]
    }).encode('utf-8')

    req = urllib.request.Request(
        'https://api.anthropic.com/v1/messages',
        data=body,
        headers={
            'Content-Type': 'application/json',
            'x-api-key': api_key,
            'anthropic-version': '2023-06-01'
        }
    )

    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            result = json.loads(resp.read().decode('utf-8'))
    except urllib.error.HTTPError as e:
        print(f"    Warning: Summary API error: HTTP {e.code}")
        return None
    except (OSError, ValueError, http.client.HTTPException, RecursionError) as e:
        # OSError: URLError and a timeout while reading the body; ValueError: not UTF-8 or not JSON, or a
        # header value urllib refuses; HTTPException: the body cut off mid-transfer (IncompleteRead);
        # RecursionError: JSON nested too deep. Only the error's class is logged: its message can carry the
        # request headers, API key included (cron.log, the refresh response).
        print(f"    Warning: Summary API error: {type(e).__name__}")
        return None
    # A response of an unexpected shape is a failed summary (None), not a failed session.
    blocks = result.get('content') if isinstance(result, dict) else None
    for block in blocks if isinstance(blocks, list) else []:
        if isinstance(block, dict) and block.get('type') == 'text' and isinstance(block.get('text'), str):
            title = block['text'].strip()
            if title:
                return title
    print("    Warning: Summary API error: no text in the response")
    return None


def count_messages(jsonl_path):
    """Count user + assistant messages in JSONL file.

    A read error is raised (the session fails this sweep and is retried), not taken for a smaller
    count: a short count would read as "no re-summary due" and drop a pending retry."""
    count = 0
    for obj in iter_jsonl_records(jsonl_path):
        if record_message(obj).get('role', '') in ('human', 'user', 'assistant'):
            count += 1
    return count


def get_summary(session_id, jsonl_path, summaries_cache, info=None):
    """Get summary from cache, or call API if missing/stale.

    info (optional dict): info['no_text'] = True when there is no cached title and the
    session has no conversation text to summarize (convert_session marks the page so
    main() does not retry it every sweep)."""
    RESUMMARIZE_THRESHOLD = 20

    cached = summaries_cache.get(session_id)
    current_msg_count = count_messages(jsonl_path)

    if cached:
        if isinstance(cached, str):
            cached = {'title': cached, 'msg_count': 0}
            summaries_cache[session_id] = cached

        # A title the user set with --rename is never replaced by an automatic
        # re-summary (the rename may be applied later, when the JSONL reappears).
        if cached.get('manual'):
            return cached.get('title')
        old_count = cached.get('msg_count', 0)
        conversation_text = ''
        if current_msg_count - old_count >= RESUMMARIZE_THRESHOLD:
            conversation_text = extract_conversation_text(jsonl_path)
        if conversation_text:
            new_title = summarize_session_api(conversation_text)
            if new_title:
                cached['title'] = new_title
                cached['msg_count'] = current_msg_count
                cached.pop('resummary_pending', None)
                print(f"    Re-summarized: {safe_text(new_title[:40])}")
            elif os.environ.get('ANTHROPIC_API_KEY'):
                # Failed (API error): main() must not skip this unchanged page next
                # sweep, or the re-summary waits for the JSONL to grow again.
                cached['resummary_pending'] = True
        else:
            # No re-summary is due, or there is no text to summarize: keep the title, and
            # drop a retry flag left by an older converter (it would rebuild the page every sweep).
            cached.pop('resummary_pending', None)
        return cached.get('title')

    conversation_text = extract_conversation_text(jsonl_path)
    if not conversation_text:
        if info is not None:
            info['no_text'] = True
        return None

    summary = summarize_session_api(conversation_text)
    if summary:
        summaries_cache[session_id] = {
            'title': summary,
            'msg_count': current_msg_count
        }
    return summary


# Bump when the session page rendering changes, so pages built by an older
# converter are rebuilt once even if their JSONL did not grow.
RENDER_FORMAT = 3   # 3: markdown images become links; nothing in a message loads by itself

# The page header also records which cached summary title it was built with, so an
# unchanged JSONL is still rebuilt when its title changes (--rename, a summary that
# arrives later). 'none' = no cached summary at render time (retried while an API key
# is set); 'notext' = none either, because the session had no conversation text to
# summarize (not retried until the JSONL changes).
NO_TEXT_MARK = 'notext'
SKIP_MARKER_RE = re.compile(
    r'<!-- cc-dash jsonl-size=(\d+) format=(\d+)(?: title=([0-9a-f]{12}|none|notext))? -->')


def title_mark(session_id, summaries_cache):
    entry = (summaries_cache or {}).get(session_id)
    title = entry.get('title') if isinstance(entry, dict) else entry
    if not title:
        return 'none'
    return hashlib.sha256(safe_text(title).encode('utf-8')).hexdigest()[:12]


HTML_TEMPLATE = """<!DOCTYPE html>
<!-- cc-dash jsonl-size={jsonl_size} format={render_format} title={title_mark} -->
<html lang="ko"
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>{title}</title>
<script src="https://cdn.jsdelivr.net/npm/marked@15.0.12/marked.min.js" integrity="sha384-948ahk4ZmxYVYOc+rxN1H2gM1EJ2Duhp7uHtZ4WSLkV4Vtx5MUqnV+l7u9B+jFv+" crossorigin="anonymous"></script>
<script src="https://cdn.jsdelivr.net/npm/dompurify@3.5.1/dist/purify.min.js" integrity="sha384-0wW2WsM7JTc/TTsxe+kNSzU+dvZH64ADzDeTAofsegjyZ0zHFqR13c2PNlRYidAV" crossorigin="anonymous"></script>
<link rel="stylesheet" href="https://cdn.jsdelivr.net/gh/highlightjs/cdn-release@11.9.0/build/styles/github.min.css" integrity="sha384-eFTL69TLRZTkNfYZOLM+G04821K1qZao/4QLJbet1pP4tcF+fdXq/9CdqAbWRl/L" crossorigin="anonymous">
<script src="https://cdn.jsdelivr.net/gh/highlightjs/cdn-release@11.9.0/build/highlight.min.js" integrity="sha384-F/bZzf7p3Joyp5psL90p/p89AZJsndkSoGwRpXcZhleCWhd8SnRuoYo4d0yirjJp" crossorigin="anonymous"></script>
<style>
  :root {{
    --bg: #faf9f5;
    --surface: #fff;
    --surface2: #f0efe8;
    --user-bg: #788c5d;
    --assistant-bg: #d97757;
    --text: #141413;
    --text-muted: #b0aea5;
    --border: #e8e6dc;
    --code-bg: #f4f3ee;
    --accent: #d97757;
  }}
  @media (prefers-color-scheme: dark) {{
    :root {{
      --bg: #141413;
      --surface: #1e1e1c;
      --surface2: #2a2a27;
      --user-bg: #788c5d;
      --assistant-bg: #d97757;
      --text: #faf9f5;
      --text-muted: #b0aea5;
      --border: #2a2a27;
      --code-bg: #1a1a18;
      --accent: #d97757;
    }}
  }}
  * {{ margin: 0; padding: 0; box-sizing: border-box; }}
  body {{
    font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif;
    background: var(--bg);
    color: var(--text);
    line-height: 1.6;
  }}
  .header {{
    background: var(--surface);
    border-bottom: 1px solid var(--border);
    padding: 20px 40px;
    position: sticky;
    top: 0;
    z-index: 100;
    backdrop-filter: blur(10px);
  }}
  .header h1 {{ font-size: 1.2em; font-weight: 600; }}
  .header .meta {{ color: var(--text-muted); font-size: 0.85em; margin-top: 4px; }}
  .header .nav {{ margin-top: 8px; }}
  .header .nav a {{
    color: var(--accent);
    text-decoration: none;
    font-size: 0.85em;
    margin-right: 16px;
  }}
  .header .nav a:hover {{ text-decoration: underline; }}
  .session-id {{
    cursor: pointer;
    border-bottom: 1px dashed var(--text-muted);
  }}
  .session-id:hover {{ color: var(--accent); }}
  .title-wrap {{
    display: inline-flex;
    align-items: center;
    gap: 8px;
  }}
  .title-edit-btn {{
    background: none;
    border: 1px solid var(--border);
    border-radius: 6px;
    color: var(--text-muted);
    cursor: pointer;
    padding: 4px 8px;
    font-size: 0.75em;
    white-space: nowrap;
  }}
  .title-edit-btn:hover {{ color: var(--accent); border-color: var(--accent); }}
  .title-input {{
    font-size: 1.2em;
    font-weight: 600;
    background: var(--code-bg);
    color: var(--text);
    border: 2px solid var(--accent);
    border-radius: 6px;
    padding: 4px 8px;
    width: 100%;
    outline: none;
  }}
  .container {{
    max-width: 900px;
    margin: 0 auto;
    padding: 20px;
  }}
  .message {{
    margin: 16px 0;
    padding: 16px 20px;
    border-radius: 12px;
    position: relative;
  }}
  .message.user {{
    background: var(--surface);
    border-left: 4px solid var(--user-bg);
  }}
  .message.assistant {{
    background: var(--surface);
    border-left: 4px solid var(--assistant-bg);
  }}
  .message.system {{
    background: var(--surface2);
    border-left: 4px solid var(--text-muted);
    font-size: 0.85em;
    color: var(--text-muted);
  }}
  .role {{
    font-size: 0.75em;
    font-weight: 700;
    text-transform: uppercase;
    letter-spacing: 0.5px;
    margin-bottom: 8px;
  }}
  .message.user .role {{ color: var(--user-bg); }}
  .message.assistant .role {{ color: var(--assistant-bg); }}
  .message.system .role {{ color: var(--text-muted); }}
  .content {{ word-wrap: break-word; line-height: 1.6; }}
  .content pre {{ white-space: pre-wrap; word-wrap: break-word; }}
  .content ul, .content ol {{ padding-left: 1.5em; margin: 8px 0; }}
  .content li {{ margin: 4px 0; }}
  .content blockquote {{ border-left: 3px solid var(--text-muted); padding-left: 12px; margin: 8px 0; color: var(--text-muted); }}
  .content table {{ border-collapse: collapse; margin: 8px 0; width: 100%; }}
  .content th, .content td {{ border: 1px solid var(--border); padding: 6px 10px; text-align: left; }}
  .content th {{ background: var(--code-bg); }}
  .content h1, .content h2, .content h3 {{ margin: 12px 0 8px; }}
  .content hr {{ border: none; border-top: 1px solid var(--border); margin: 12px 0; }}
  .content p {{ margin: 8px 0; }}
  .tool-use {{
    background: var(--code-bg);
    border: 1px solid var(--border);
    border-radius: 8px;
    padding: 12px;
    margin: 8px 0;
    font-size: 0.85em;
  }}
  .tool-use summary {{
    cursor: pointer;
    font-weight: 600;
    color: var(--accent);
  }}
  .tool-use pre {{
    margin-top: 8px;
    overflow-x: auto;
    white-space: pre-wrap;
    word-break: break-all;
  }}
  code {{
    background: var(--code-bg);
    padding: 2px 6px;
    border-radius: 4px;
    font-size: 0.9em;
    font-family: 'SF Mono', 'Fira Code', monospace;
  }}
  pre {{
    background: var(--code-bg);
    padding: 12px;
    border-radius: 8px;
    overflow-x: auto;
    margin: 8px 0;
  }}
  pre code {{
    background: none;
    padding: 0;
  }}
  .timestamp {{
    color: var(--text-muted);
    font-size: 0.75em;
    float: right;
  }}
  .search-highlight {{
    background: yellow;
    color: black;
    padding: 1px 2px;
    border-radius: 2px;
  }}
  @keyframes pulse {{ 0%,100% {{ opacity: 1; }} 50% {{ opacity: 0.3; }} }}
</style>
</head>
<body data-sid="{session_id}" data-jsonl-size="{jsonl_size}">
<div class="header">
  <div class="title-wrap">
    <h1 id="sessionTitle">{title}</h1>
    <button class="title-edit-btn" onclick="startTitleEdit()">수정</button>
  </div>
  <div class="meta">{meta}</div>
{damaged_note}  <div style="margin-top:6px;font-size:0.85em;">
    <span id="activeInfo"></span>
  </div>
  <div class="nav">
    <a href="index.html">&larr; 전체 목록</a>
    <a href="search.html">검색</a>
    <a href="#" onclick="exportPage(); return false;">내보내기</a>
    <button id="resumeBtn" onclick="resumeSession()" style="padding:4px 12px;border:1px solid var(--accent);border-radius:6px;background:var(--accent);color:#fff;font-size:0.85em;cursor:pointer;">활성</button>
    <button id="hideBtn" onclick="toggleHideSession()" style="padding:4px 12px;border:1px solid var(--border);border-radius:6px;background:none;color:var(--text-muted);font-size:0.85em;cursor:pointer;margin-left:4px;">숨기기</button>
  </div>
</div>
<div class="container">
{messages}
</div>
<script>
function copyText(text, el) {{
  if (navigator.clipboard && navigator.clipboard.writeText) {{
    navigator.clipboard.writeText(text).catch(function() {{}});
  }} else {{
    var ta = document.createElement('textarea');
    ta.value = text;
    ta.style.cssText = 'position:fixed;left:-9999px';
    document.body.appendChild(ta);
    ta.select();
    document.execCommand('copy');
    document.body.removeChild(ta);
  }}
  var orig = el.textContent;
  el.textContent = '복사됨!';
  setTimeout(function() {{ el.textContent = orig; }}, 5000);
}}
</script>
<script>
(function() {{
  function timeAgo(date) {{
    const now = new Date();
    const seconds = Math.floor((now - date) / 1000);
    if (seconds < 0) return '방금 전';
    if (seconds < 60) return seconds + '초 전';
    const minutes = Math.floor(seconds / 60);
    if (minutes < 60) return minutes + '분 전';
    const hours = Math.floor(minutes / 60);
    if (hours < 24) return hours + '시간 전';
    const days = Math.floor(hours / 24);
    if (days < 30) return days + '일 전';
    const months = Math.floor(days / 30);
    if (months < 12) return months + '개월 전';
    const years = Math.floor(days / 365);
    return years + '년 전';
  }}
  document.querySelectorAll('.time-ago').forEach(function(el) {{
    var d = new Date(el.dataset.time);
    el.textContent = timeAgo(d);
  }});
}})();
</script>
<script>
(function() {{
  var hasMarked = typeof marked !== 'undefined';
  if (hasMarked) marked.setOptions({{
    highlight: function(code, lang) {{
      if (typeof hljs !== 'undefined' && lang && hljs.getLanguage(lang)) {{
        return hljs.highlight(code, {{language: lang}}).value;
      }}
      return code;
    }},
    breaks: true,
    gfm: true
  }});
  // Markdown images become plain links: an <img> would make the browser fetch the
  // URL as soon as the page opens (a tracking beacon planted in a conversation).
  function escAttr(s) {{
    return String(s).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;').replace(/'/g, '&#39;');
  }}
  if (hasMarked) marked.use({{ renderer: {{
    image: function(tok) {{
      var href = (tok && tok.href) || '';
      var label = '[image: ' + ((tok && tok.text) || '') + ']';
      if (/^https?:\\/\\//i.test(href)) return '<a href="' + escAttr(href) + '">' + escAttr(label) + '</a>';
      return escAttr(label);
    }}
  }} }});
  // Nothing that loads by itself survives sanitizing: no media tags, no src/srcset/
  // poster/background, no inline style (CSS url()), and no SVG/MathML.
  var PURIFY_CFG = {{
    USE_PROFILES: {{html: true}},
    FORBID_TAGS: ['img', 'picture', 'source', 'video', 'audio', 'track', 'style', 'form'],
    FORBID_ATTR: ['src', 'srcset', 'poster', 'background', 'style', 'formaction', 'action']
  }};
  function b64DecodeUTF8(str) {{
    var bytes = Uint8Array.from(atob(str), function(c) {{ return c.charCodeAt(0); }});
    return new TextDecoder('utf-8').decode(bytes);
  }}
  // Conversation text is untrusted (it can carry prompt-injected HTML), so the
  // marked output is always sanitized. If marked or DOMPurify failed to load (or
  // a block fails to render), show the raw markdown as plain text instead of
  // inserting unsanitized HTML or leaving the message empty (fail-closed).
  var canRender = hasMarked && typeof DOMPurify !== 'undefined' && DOMPurify.isSupported;
  document.querySelectorAll('.markdown-raw').forEach(function(el) {{
    var raw = b64DecodeUTF8(el.dataset.md);
    if (canRender) {{
      try {{
        el.innerHTML = DOMPurify.sanitize(marked.parse(raw), PURIFY_CFG);
        return;
      }} catch (e) {{}}
    }}
    el.textContent = raw;
    el.style.whiteSpace = 'pre-wrap';
  }});
}})();
</script>
<script>
var SID = document.body.dataset.sid;
var TITLE_KEY = 'title_' + SID;
var ORIGINAL_TITLE = document.getElementById('sessionTitle').textContent;

(function loadCustomTitle() {{
  var saved = localStorage.getItem(TITLE_KEY);
  if (saved) {{
    document.getElementById('sessionTitle').textContent = saved;
    document.title = saved;
    addEditedBadge();
  }}
}})();

(function() {{
  var sid = document.body.dataset.sid;
  fetch('/active')
    .then(function(r) {{ if (!r.ok) throw new Error('active'); return r.json(); }})
    .then(function(activeMap) {{
      var info = activeMap[sid];
      if (info) {{
        var el = document.getElementById('activeInfo');
        el.innerHTML = '<span style="display:inline-block;width:8px;height:8px;background:#d97757;border-radius:50%;animation:pulse 1.5s ease-in-out infinite;vertical-align:middle;margin-right:4px;"></span><span style="color:#d97757;font-weight:600;">활성</span>';
      }}
    }})
    .catch(function() {{}});
}})();

function addEditedBadge() {{
  if (document.getElementById('editedBadge')) return;
  var badge = document.createElement('span');
  badge.id = 'editedBadge';
  badge.textContent = '(수정됨)';
  badge.style.cssText = 'font-size:0.6em; color:var(--text-muted); font-weight:400; margin-left:8px;';
  document.getElementById('sessionTitle').appendChild(badge);
}}

function startTitleEdit() {{
  var h1 = document.getElementById('sessionTitle');
  var current = localStorage.getItem(TITLE_KEY) || ORIGINAL_TITLE;
  var wrap = h1.parentElement;
  var input = document.createElement('input');
  input.type = 'text';
  input.value = current;
  input.className = 'title-input';
  h1.style.display = 'none';
  wrap.querySelector('.title-edit-btn').style.display = 'none';
  wrap.insertBefore(input, h1);
  input.focus();
  input.select();

  function finish(val) {{
    input.remove();
    h1.style.display = '';
    wrap.querySelector('.title-edit-btn').style.display = '';
    if (val !== null && val !== current) {{
      var oldBadge = document.getElementById('editedBadge');
      if (oldBadge) oldBadge.remove();
      h1.textContent = val;
      document.title = val;
      localStorage.setItem(TITLE_KEY, val);
      fetch('/rename/' + SID + '?title=' + encodeURIComponent(val))
        .then(function(r) {{ return r.json(); }})
        .then(function(data) {{
          // The title stays in this browser either way; tell the user what the server kept.
          if (data && data.status === 'partial') alert('제목은 저장했지만 페이지나 목록을 모두 갱신하지는 못했습니다: ' + (data.message || ''));
          else if (data && data.status === 'unknown') alert('서버에 제목이 저장됐는지 확인하지 못했습니다. 바꾼 제목은 이 브라우저에만 남아 있을 수 있습니다.');
          else if (!data || data.status !== 'ok') alert('제목 저장 실패: ' + ((data && (data.message || data.error)) || ''));
        }})
        .catch(function() {{ alert('서버에 연결할 수 없습니다.'); }});
      addEditedBadge();
    }}
  }}
  input.addEventListener('keydown', function(e) {{
    if (e.key === 'Enter') {{ var v = input.value.trim(); finish(v || current); }}
    if (e.key === 'Escape') finish(null);
  }});
  input.addEventListener('blur', function() {{
    var v = input.value.trim();
    finish(v || current);
  }});
}}

function exportPage() {{
  var clone = document.documentElement.cloneNode(true);
  clone.querySelectorAll('.markdown-raw').forEach(function(el) {{
    el.removeAttribute('data-md');
    el.classList.remove('markdown-raw');
  }});
  clone.querySelectorAll('script[src], link[href*="cdn"]').forEach(function(el) {{ el.remove(); }});
  var html = '<!DOCTYPE html>\\n<html lang="en">' + clone.innerHTML + '</html>';
  var blob = new Blob([html], {{type: 'text/html;charset=utf-8'}});
  var a = document.createElement('a');
  a.href = URL.createObjectURL(blob);
  a.download = document.title.replace(/[^\\w\\s-]/g, '').trim() + '.html';
  a.click();
  URL.revokeObjectURL(a.href);
}}

(function() {{
  var sid = document.body.dataset.sid;
  var btn = document.getElementById('hideBtn');
  fetch('/hidden')
    .then(function(r) {{ return r.json(); }})
    .then(function(list) {{
      var hidden = new Set(list);
      if (hidden.has(sid)) {{
        btn.textContent = '숨기기 해제';
        btn.style.borderColor = 'var(--accent)';
        btn.style.color = 'var(--accent)';
      }}
    }})
    .catch(function() {{}});
}})();

window.toggleHideSession = function() {{
  var sid = document.body.dataset.sid;
  var btn = document.getElementById('hideBtn');
  btn.disabled = true;
  // Read the list fresh, change one id, save it, and show the new state only once the save
  // succeeded: a failed read must never be saved back as an empty list.
  fetch('/hidden')
    .then(function(r) {{ return r.ok ? r.json() : null; }})
    .then(function(list) {{
      if (!Array.isArray(list)) throw new Error('hidden list');
      var hidden = new Set(list);
      var nowHidden = !hidden.has(sid);
      if (nowHidden) hidden.add(sid); else hidden.delete(sid);
      return fetch('/hidden-update', {{
        method: 'POST',
        headers: {{'Content-Type': 'application/json'}},
        body: JSON.stringify(Array.from(hidden))
      }}).then(function(r) {{ return r.json().catch(function() {{ return null; }}); }})
        .then(function(data) {{
          if (!data || data.status !== 'ok') throw new Error('hidden save');
          btn.textContent = nowHidden ? '숨기기 해제' : '숨기기';
          btn.style.borderColor = nowHidden ? 'var(--accent)' : 'var(--border)';
          btn.style.color = nowHidden ? 'var(--accent)' : 'var(--text-muted)';
        }});
    }})
    .catch(function() {{ alert('숨김 목록을 읽거나 저장하지 못했습니다. 잠시 뒤 다시 시도하세요.'); }})
    .then(function() {{ btn.disabled = false; }});
}};

function resumeSession() {{
  var sid = document.body.dataset.sid;
  var btn = document.getElementById('resumeBtn');
  btn.textContent = '시작 중...';
  btn.disabled = true;
  fetch('/start/' + sid)
    .then(function(r) {{ return r.json(); }})
    .then(function(data) {{
      if (data.status === 'ok') {{
        btn.textContent = '활성됨';
        btn.style.background = '#788c5d';
        btn.style.borderColor = '#788c5d';
      }} else {{
        // Nothing was started: let the user try again.
        btn.textContent = '활성';
        btn.disabled = false;
        alert('세션 시작 실패: ' + (data.message || ''));
      }}
    }})
    .catch(function() {{
      btn.textContent = '활성';
      btn.disabled = false;
      alert('서버에 연결할 수 없습니다.');
    }});
}}
</script>
<div style="position:fixed;right:16px;bottom:16px;display:flex;flex-direction:column;gap:8px;z-index:200;">
  <button onclick="window.scrollTo({{top:0,behavior:'smooth'}})" style="width:40px;height:40px;border-radius:50%;border:1px solid var(--border);background:var(--surface);color:var(--text-muted);font-size:1.2em;cursor:pointer;box-shadow:0 2px 8px rgba(0,0,0,0.15);">&#9650;</button>
  <button onclick="window.scrollTo({{top:document.body.scrollHeight,behavior:'smooth'}})" style="width:40px;height:40px;border-radius:50%;border:1px solid var(--border);background:var(--surface);color:var(--text-muted);font-size:1.2em;cursor:pointer;box-shadow:0 2px 8px rgba(0,0,0,0.15);">&#9660;</button>
</div>
</body>
</html>"""


def markdown_to_html(text):
    """Simple markdown to HTML conversion."""
    if not text:
        return ""
    text = html.escape(text)
    text = re.sub(
        r'```(\w*)\n(.*?)```',
        lambda m: f'<pre><code class="lang-{m.group(1)}">{m.group(2)}</code></pre>',
        text, flags=re.DOTALL
    )
    text = re.sub(r'`([^`]+)`', r'<code>\1</code>', text)
    text = re.sub(r'\*\*(.+?)\*\*', r'<strong>\1</strong>', text)
    text = re.sub(r'\*(.+?)\*', r'<em>\1</em>', text)
    text = re.sub(r'^### (.+)$', r'<h3>\1</h3>', text, flags=re.MULTILINE)
    text = re.sub(r'^## (.+)$', r'<h2>\1</h2>', text, flags=re.MULTILINE)
    text = re.sub(r'^# (.+)$', r'<h1>\1</h1>', text, flags=re.MULTILINE)
    text = re.sub(r'\[([^\]]+)\]\(([^)]+)\)', r'<a href="\2" target="_blank">\1</a>', text)
    text = text.replace('\n', '<br>\n')
    return text


def extract_text_from_content(content, role='assistant', stats=None):
    """Split message content into ordered segments.

    Returns a list of (kind, value) tuples:
      ('text', str)  -- conversation text (untrusted; rendered as markdown and
                        sanitized in the browser, never inserted as raw HTML)
      ('html', str)  -- tool_use/tool_result blocks already built from escaped values

    A text or tool-result text that is not a string (null, a number, a list) is
    left out and counted in stats['bad_fields'] (no empty block is made for it).
    """
    def text_or_count(value):
        if isinstance(value, str):
            return value
        if stats is not None:
            stats['bad_fields'] = stats.get('bad_fields', 0) + 1
        return None
    if isinstance(content, str):
        return [('text', content)]
    if isinstance(content, list):
        parts = []
        for block in content:
            if isinstance(block, dict):
                if block.get('type') == 'text':
                    text = text_or_count(block.get('text'))
                    if text is not None:
                        parts.append(('text', text))
                elif block.get('type') == 'tool_use':
                    tool_name = block.get('name', 'unknown')
                    tool_input = block.get('input', {})
                    input_str = json.dumps(tool_input, ensure_ascii=False, indent=2)
                    if len(input_str) > 500:
                        input_str = input_str[:500] + '\n... (truncated)'
                    parts.append(('html',
                        f'<details class="tool-use"><summary>Tool: {html.escape(str(tool_name))}</summary>'
                        f'<pre>{html.escape(input_str)}</pre></details>'
                    ))
                elif block.get('type') == 'tool_result':
                    if role in ('human', 'user'):
                        continue
                    result_content = block.get('content', '')
                    if isinstance(result_content, list):
                        for rc in result_content:
                            if isinstance(rc, dict) and rc.get('type') == 'text':
                                result_text = text_or_count(rc.get('text'))
                                if result_text is None:
                                    continue
                                if len(result_text) > 300:
                                    result_text = result_text[:300] + '... (truncated)'
                                parts.append(('html',
                                    f'<details class="tool-use"><summary>Tool Result</summary>'
                                    f'<pre>{html.escape(result_text)}</pre></details>'
                                ))
                    elif isinstance(result_content, str):
                        if len(result_content) > 300:
                            result_content = result_content[:300] + '... (truncated)'
                        parts.append(('html',
                            f'<details class="tool-use"><summary>Tool Result</summary>'
                            f'<pre>{html.escape(result_content)}</pre></details>'
                        ))
        return parts
    # Top-level content that is neither text nor a list of blocks (an object, a number):
    # left out and counted like a text field that is not text, as the summary and the
    # search leave it out (content_text).
    text_or_count(content)
    return []


_INJECTED_TAG_PATTERNS = [
    re.compile(r'<%s>.*?</%s>' % (t, t), re.DOTALL)
    for t in ('system-reminder', 'local-command-caveat', 'command-name',
              'command-message', 'command-args', 'local-command-stdout')
]


def clean_injected_tags(text):
    """Remove system-reminder and local command tags from conversation text."""
    for pat in _INJECTED_TAG_PATTERNS:
        text = pat.sub('', text).strip()
    return text


def build_session_meta_html(session_id, start_dt, end_dt, msg_count):
    """Build meta HTML for session detail page header."""
    start_str = start_dt.strftime('%Y-%m-%d %H:%M')
    if start_dt.date() == end_dt.date():
        end_str = end_dt.strftime('%H:%M')
    else:
        end_str = end_dt.strftime('%Y-%m-%d %H:%M')
    duration = format_duration(end_dt - start_dt)
    end_iso = end_dt.strftime('%Y-%m-%dT%H:%M:%S+09:00')

    short_id = session_id[:8]
    is_agent = session_id.startswith('agent-')

    if is_agent:
        return (
            f'<span class="session-id" '
            f'title="서브에이전트 세션 (resume 불가)" '
            f'style="cursor:default;opacity:0.6">'
            f'Session: {short_id}...</span>'
            f' | {start_str} &rarr; {end_str} ({duration}) | {msg_count} messages'
            f' | <span class="time-ago" data-time="{end_iso}"></span>'
        )

    copy_cmd = f'claude --resume {session_id} --remote-control'
    return (
        f'<span class="session-id" '
        f"onclick=\"copyText('{copy_cmd}',this)\" "
        f'title="Click to copy: {copy_cmd}">'
        f'Session: {short_id}...</span>'
        f' | {start_str} &rarr; {end_str} ({duration}) | {msg_count} messages'
        f' | <span class="time-ago" data-time="{end_iso}"></span>'
    )


def damaged_note_html(damaged):
    """One line under the header when lines were skipped (outside .meta, which
    collect_existing_sessions parses)."""
    if not damaged:
        return ''
    return ('  <div class="damaged-note" style="margin-top:4px;font-size:0.85em;'
            'color:var(--text-muted);">'
            f'{html.escape(t("damaged_lines").format(n=damaged))}</div>\n')


def convert_session(jsonl_path, summaries_cache=None):
    """Convert a JSONL session file to HTML."""
    session_id = Path(jsonl_path).stem
    # Record the size before reading: lines appended while we read or summarize
    # are not in this HTML, so the next sweep must see the file as changed.
    jsonl_size = os.path.getsize(jsonl_path)
    messages_html = []
    first_user_msg = ""
    msg_count = 0
    first_dt = None
    last_dt = None
    read_stats = {'damaged': 0, 'bad_fields': 0}

    for obj in iter_jsonl_records(jsonl_path, read_stats):
        msg_type = obj.get('type', '')
        timestamp = obj.get('timestamp', '')
        dt = None
        time_str = ''
        if timestamp:
            try:
                dt = datetime.fromisoformat(timestamp.replace('Z', '+00:00'))
                dt_local = to_local(dt)
                time_str = dt_local.strftime('%H:%M:%S')
                if first_dt is None:
                    first_dt = dt_local
                last_dt = dt_local
            except (ValueError, AttributeError):
                pass

        message = record_message(obj)
        role = message.get('role', msg_type)
        content = message.get('content', '')

        if not content:
            continue

        segments = []
        for kind, value in extract_text_from_content(content, role=role, stats=read_stats):
            if kind == 'text':
                value = clean_injected_tags(value or '')
            if value and value.strip():
                segments.append((kind, value))
        if not segments:
            continue
        text_clean = '\n'.join(v for k, v in segments if k == 'text')

        # Filter system-injected skill prompts
        if role in ('human', 'user') and re.match(r'^#\s+\w+.*Skill', text_clean):
            continue

        if role in ('human', 'user'):
            role_class = 'user'
            role_label = 'User'
            if not first_user_msg and text_clean:
                plain = re.sub(r'<[^>]+>', '', text_clean)
                first_user_msg = plain[:80].strip()
        elif role in ('assistant',):
            role_class = 'assistant'
            role_label = 'Claude'
        else:
            role_class = 'system'
            role_label = html.escape(str(role).capitalize())

        # Text segments are never inserted as raw HTML: they go to the browser
        # as base64 markdown and are sanitized after marked.parse. Only the
        # tool blocks (built from escaped values above) are inlined as HTML.
        rendered_parts = []
        for kind, value in segments:
            if kind == 'html':
                rendered_parts.append(value)
            else:
                encoded = base64.b64encode(safe_text(value).encode('utf-8')).decode('ascii')
                rendered_parts.append(f'<div class="markdown-raw" data-md="{encoded}"></div>')
        rendered = '\n'.join(rendered_parts)

        time_html = f'<span class="timestamp">{time_str}</span>' if time_str else ''
        messages_html.append(
            f'<div class="message {role_class}">'
            f'{time_html}'
            f'<div class="role">{role_label}</div>'
            f'<div class="content">{rendered}</div>'
            f'</div>'
        )
        msg_count += 1

    damaged = read_stats['damaged']
    if damaged:
        # Count only: the damaged bytes are never logged or shown.
        print(f"    Skipped {damaged} unreadable line(s): {session_id}")
    if read_stats['bad_fields']:
        # Same rule as a damaged line: left out and counted, not a failed session.
        print(f"    Skipped {read_stats['bad_fields']} text field(s) that are not text: {session_id}")
    if msg_count == 0:
        return None

    if first_dt is None:
        first_dt = datetime.now(LOCAL_TZ)
    if last_dt is None:
        last_dt = first_dt

    summary = None
    summary_info = {}
    if summaries_cache is not None:
        summary = get_summary(session_id, jsonl_path, summaries_cache, summary_info)
    page_title_mark = title_mark(session_id, summaries_cache)
    if page_title_mark == 'none' and summary_info.get('no_text'):
        page_title_mark = NO_TEXT_MARK
    title = summary if summary else (first_user_msg if first_user_msg else session_id[:8])
    title = title.replace('\n', ' ').replace('\r', ' ').strip()

    meta = build_session_meta_html(session_id, first_dt, last_dt, msg_count)

    output_html = HTML_TEMPLATE.format(
        title=html.escape(title),
        session_id=session_id,
        jsonl_size=jsonl_size,
        render_format=RENDER_FORMAT,
        title_mark=page_title_mark,
        meta=meta,
        damaged_note=damaged_note_html(damaged),
        messages='\n'.join(messages_html)
    )

    output_html = localize_html(output_html)
    output_path = os.path.join(OUTPUT_DIR, f"{session_id}.html")
    # Swapped in whole, so an interrupted write never leaves a truncated page whose
    # head marker would make later sweeps skip it.
    def keep_old_format(path):
        # An old-format page is kept before the JSONL rebuild replaces it (the JSONL may
        # no longer hold everything the page showed). Every caller (sweep, --rename) passes here.
        # Only "no page there" skips the copy: os.path.isfile() also says False on a disk or
        # permission error, and the page would then be replaced without being kept.
        try:
            head = _read_head(path)
        except FileNotFoundError:
            return
        if not is_current_page(head):
            keep_original(path)
    write_atomic(output_path, output_html, before_replace=keep_old_format)

    return {
        'session_id': session_id,
        'title': title,
        'start_date': first_dt.strftime('%Y-%m-%d %H:%M'),
        'end_date': last_dt.strftime('%Y-%m-%d %H:%M'),
        'duration': format_duration(last_dt - first_dt),
        'msg_count': msg_count,
        'path': output_path
    }


def build_index(sessions):
    """Generate the index page (excludes agent sessions)."""
    sessions = [s for s in sessions if not s['session_id'].startswith('agent-')]
    sessions.sort(key=lambda s: s.get('end_date', s.get('date', '')), reverse=True)

    rows = []
    for s in sessions:
        start = s.get('start_date', s.get('date', ''))
        end = s.get('end_date', start)
        duration = s.get('duration', '')
        end_iso = ''
        if end:
            end_iso = end.replace(' ', 'T') + ':00+09:00'

        rows.append(
            f'<tr data-sid="{s["session_id"]}">'
            f'<td><a href="{s["session_id"]}.html" data-sid="{s["session_id"]}">{html.escape(s["title"])}</a></td>'
            f'<td class="sid-cell" data-sid="{s["session_id"]}">{s["session_id"][:8]}</td>'
            f'<td class="start-cell"></td>'
            f'<td class="time-ago" data-time="{end_iso}"></td>'
            f'<td>{html.escape(start)}</td>'
            f'<td>{html.escape(end)}</td>'
            f'<td>{html.escape(duration)}</td>'
            f'<td>{s["msg_count"]}</td>'
            f'</tr>'
        )

    tbody_content = ''.join(rows)
    if not sessions:
        # 빈 상태(세션 0건)에도 안내 페이지를 렌더한다. index.html 미생성 시 첫 접속이
        # 404 가 되던 문제(설치기 대시보드 필수설치화 후 모든 사용자가 밟음) 대응.
        # 문구는 t() 로 미리 지역화(localize_html 재변환 충돌 없음). 새로고침은 /refresh 후 reload.
        tbody_content = (
            '<tr class="empty-state"><td colspan="8" '
            'style="text-align:center;padding:48px 16px;color:var(--text-muted);">'
            f'<div style="font-size:1.05em;margin-bottom:8px;">{html.escape(t("empty_title"))}</div>'
            f'<div style="margin-bottom:16px;">{html.escape(t("empty_hint"))}</div>'
            '<button type="button" onclick="'
            # Same request path as pull to refresh (dashRefresh in the page script: one at a time, 70 s limit).
            "dashRefresh(function(d){"
            "if(!d)alert('서버에 연결할 수 없습니다.');"
            "else if(d.status!=='ok')alert('세션 변환 '+(d.status==='partial'?'일부 실패':'실패')+': '+(d.message||d.output||''));"
            "location.reload();})"
            f'" style="padding:6px 16px;cursor:pointer;">{html.escape(t("empty_refresh"))}</button>'
            '</td></tr>'
        )

    INDEX_TEMPLATE = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<meta name="apple-mobile-web-app-capable" content="yes">
<meta name="apple-mobile-web-app-status-bar-style" content="default">
<meta name="apple-mobile-web-app-title" content="Dashboard">
<link rel="apple-touch-icon" href="icon.png">
<title>Claude Code 대화 기록</title>
<style>
  :root {
    --bg: #faf9f5;
    --surface: #fff;
    --text: #141413;
    --text-muted: #b0aea5;
    --border: #e8e6dc;
    --accent: #d97757;
    --accent-hover: #c4623f;
    --blue: #6a9bcc;
    --green: #788c5d;
  }
  @media (prefers-color-scheme: dark) {
    :root {
      --bg: #141413;
      --surface: #1e1e1c;
      --text: #faf9f5;
      --text-muted: #b0aea5;
      --border: #2a2a27;
      --accent: #d97757;
      --accent-hover: #e8896b;
      --blue: #6a9bcc;
      --green: #788c5d;
    }
  }
  * { margin: 0; padding: 0; box-sizing: border-box; }
  body {
    font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif;
    background: var(--bg);
    color: var(--text);
    line-height: 1.6;
    padding: 40px;
  }
  .claude-bot-wrap {
    display: flex;
    align-items: flex-end;
    gap: 20px;
    margin-bottom: 24px;
  }
  .claude-bot-wrap h1 {
    font-size: 1.4em;
    font-weight: 600;
    color: var(--text);
  }
  .claude-bot-svg {
    flex-shrink: 0;
    animation: pixel-hop 1s steps(2) infinite;
  }
  .claude-bot-svg .eye {
    animation: pixel-blink 3s steps(1) infinite;
  }
  .claude-bot-svg .leg1 { animation: pixel-walk-a 0.5s steps(1) infinite; }
  .claude-bot-svg .leg2 { animation: pixel-walk-b 0.5s steps(1) infinite; }
  .claude-bot-svg .leg3 { animation: pixel-walk-a 0.5s steps(1) infinite 0.25s; }
  .claude-bot-svg .leg4 { animation: pixel-walk-b 0.5s steps(1) infinite 0.25s; }
  @keyframes pixel-hop {
    0%,100% { transform: translateY(0); }
    50% { transform: translateY(-4px); }
  }
  @keyframes pixel-blink {
    0%,40%,50%,100% { opacity: 1; }
    44%,48% { opacity: 0; }
  }
  @keyframes pixel-walk-a {
    0%,100% { transform: translateY(0); }
    50% { transform: translateY(3px); }
  }
  @keyframes pixel-walk-b {
    0%,100% { transform: translateY(3px); }
    50% { transform: translateY(0); }
  }
  .subtitle { color: var(--text-muted); margin-bottom: 24px; font-size: 0.9em; }
  table {
    width: 100%;
    border-collapse: collapse;
  }
  thead {
    position: sticky;
    top: 0;
    z-index: 10;
  }
  th, td {
    text-align: left;
    padding: 10px 12px;
    border-bottom: 1px solid var(--border);
  }
  th {
    background: var(--accent);
    color: #fff;
    font-size: 0.75em;
    text-transform: uppercase;
    letter-spacing: 0.5px;
    white-space: nowrap;
    border-bottom: 2px solid var(--accent-hover);
  }
  td a {
    color: var(--accent);
    text-decoration: none;
  }
  td a:hover { text-decoration: underline; color: var(--accent-hover); }
  tr:hover { background: var(--surface); }
  td:nth-child(1) { max-width: 400px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  td:nth-child(2) { white-space: nowrap; }
  td:nth-child(3) { white-space: nowrap; text-align: center; }
  td:nth-child(4) { font-size: 0.82em; white-space: nowrap; }
  td:nth-child(5), td:nth-child(6) { font-size: 0.82em; white-space: nowrap; }
  td:nth-child(7) { font-size: 0.82em; white-space: nowrap; color: var(--text-muted); }
  td:nth-child(8) { font-size: 0.82em; text-align: left; }
  tr.inactive td { color: var(--text-muted); }
  tr.inactive td a { color: var(--text-muted); }
  tr.inactive td a:hover { color: var(--accent); }
  .sid-cell {
    font-family: 'SF Mono', 'Fira Code', monospace;
    font-size: 0.72em;
    color: var(--text-muted);
    cursor: pointer;
    white-space: nowrap;
  }
  .sid-cell:hover { color: var(--accent); }
  .stop-btn {
    display: inline-block;
    padding: 2px 8px;
    border: 1px solid #c44;
    border-radius: 4px;
    font-size: 0.75em;
    color: #c44;
    cursor: pointer;
    background: none;
    vertical-align: middle;
  }
  .stop-btn:hover { background: #c44; color: #fff; }
  th.sortable { cursor: pointer; user-select: none; }
  th.sortable:hover { background: var(--accent-hover); }
  th .sort-arrow { margin-left: 4px; font-size: 0.9em; }
  .on-air-dot {
    display: inline-block;
    width: 10px;
    height: 10px;
    background: #d97757;
    border-radius: 50%;
    animation: pulse 1.5s ease-in-out infinite;
  }
  @keyframes pulse { 0%,100% { opacity: 1; } 50% { opacity: 0.3; } }
  .start-btn {
    display: inline-block;
    padding: 2px 8px;
    border: 1px solid var(--accent);
    border-radius: 4px;
    font-size: 0.75em;
    color: var(--accent);
    cursor: pointer;
    background: none;
    vertical-align: middle;
  }
  .start-btn:hover { background: var(--accent); color: #fff; }
  .search-box {
    margin-bottom: 24px;
    display: flex;
    align-items: center;
    gap: 8px;
  }
  .search-box input {
    max-width: 400px;
    padding: 8px 12px;
    border: 1px solid var(--border);
    border-radius: 8px;
    background: var(--surface);
    color: var(--text);
    font-size: 0.9em;
    outline: none;
  }
  .search-box input:focus { border-color: var(--accent); }
  .search-box button {
    padding: 8px 16px;
    border: 1px solid var(--accent);
    border-radius: 8px;
    background: var(--accent);
    color: #fff;
    font-size: 0.9em;
    cursor: pointer;
  }
  .search-box button:hover { background: var(--accent-hover); border-color: var(--accent-hover); }
  .new-session-bar {
    position: fixed;
    bottom: 0;
    left: 0;
    right: 0;
    background: var(--surface);
    border-top: 1px solid var(--border);
    padding: 16px 40px;
    z-index: 100;
    display: flex;
    gap: 12px;
    align-items: flex-end;
  }
  .new-session-bar textarea {
    flex: 1;
    min-height: 60px;
    max-height: 150px;
    padding: 12px;
    border: 1px solid var(--border);
    border-radius: 8px;
    background: var(--bg);
    color: var(--text);
    font-family: inherit;
    font-size: 0.95em;
    line-height: 1.5;
    resize: vertical;
    outline: none;
  }
  .new-session-bar textarea:focus { border-color: var(--accent); }
  .new-session-bar textarea::placeholder { color: var(--text-muted); }
  .new-session-bar button {
    padding: 12px 24px;
    border: none;
    border-radius: 8px;
    background: var(--accent);
    color: #fff;
    font-size: 0.9em;
    cursor: pointer;
    white-space: nowrap;
    flex-shrink: 0;
  }
  .new-session-bar button:hover { background: var(--accent-hover); }
  body { padding-bottom: 120px; }
  @media (max-width: 768px) {
    body { padding: 16px; padding-bottom: 100px; }
    .claude-bot-wrap { gap: 12px; margin-bottom: 16px; }
    .claude-bot-wrap h1 { font-size: 1.1em; }
    .claude-bot-svg { width: 40px; height: 35px; }
    .subtitle { margin-bottom: 16px; font-size: 0.85em; }
    .search-box { margin-bottom: 16px; }
    .search-box input { max-width: 100%; flex: 1; }
    table { font-size: 0.85em; }
    th:nth-child(2), td:nth-child(2),
    th:nth-child(5), td:nth-child(5),
    th:nth-child(6), td:nth-child(6),
    th:nth-child(7), td:nth-child(7) { display: none; }
    td:nth-child(1) { max-width: 200px; }
    .start-btn, .stop-btn { font-size: 0.7em; padding: 2px 6px; margin: 0; }
    th, td { padding: 8px 6px; }
    .new-session-bar { padding: 12px 16px; gap: 8px; }
    .new-session-bar textarea { min-height: 44px; font-size: 0.9em; }
    .new-session-bar button { padding: 10px 16px; font-size: 0.85em; }
  }
</style>
</head>
<body>
<div class="claude-bot-wrap">
  <svg class="claude-bot-svg" width="64" height="56" viewBox="0 0 64 56" fill="none" shape-rendering="crispEdges">
    <rect x="0" y="16" width="8" height="8" fill="var(--accent)"/>
    <rect x="56" y="16" width="8" height="8" fill="var(--accent)"/>
    <rect x="12" y="0" width="40" height="8" fill="var(--accent)"/>
    <rect x="8" y="8" width="48" height="24" fill="var(--accent)"/>
    <rect class="eye" x="20" y="14" width="6" height="8" fill="var(--bg)"/>
    <rect class="eye" x="38" y="14" width="6" height="8" fill="var(--bg)"/>
    <rect class="leg1" x="12" y="32" width="8" height="12" fill="var(--accent)"/>
    <rect class="leg2" x="24" y="32" width="8" height="12" fill="var(--accent)"/>
    <rect class="leg3" x="36" y="32" width="8" height="12" fill="var(--accent)"/>
    <rect class="leg4" x="48" y="32" width="8" height="12" fill="var(--accent)"/>
  </svg>
  <h1>Claude Code 대화 기록</h1>
</div>
<div class="subtitle">총 %%SESSION_COUNT%%개 세션</div>
<div class="search-box">
  <input type="text" id="searchInput" placeholder="대화 내용 검색...">
  <button onclick="goSearch()">검색</button>
</div>
<div style="margin-bottom:16px;">
  <label style="font-size:0.85em;cursor:pointer;color:var(--text-muted);display:flex;align-items:center;gap:4px;">
    <input type="checkbox" id="activeOnly"> 활성 세션만 보기
  </label>
  <label style="font-size:0.85em;cursor:pointer;color:var(--text-muted);display:flex;align-items:center;gap:4px;">
    <input type="checkbox" id="showHidden"> 숨긴 세션 보기
  </label>
</div>
<table id="sessionTable">
<thead><tr><th>대화</th><th>ID</th><th>조작</th><th class="sortable" data-col="3" data-type="time">마지막 대화<span class="sort-arrow">&#9660;</span></th><th class="sortable" data-col="4" data-type="text">시작<span class="sort-arrow"></span></th><th class="sortable" data-col="5" data-type="text">종료<span class="sort-arrow"></span></th><th class="sortable" data-col="6" data-type="duration">지속<span class="sort-arrow"></span></th><th class="sortable" data-col="7" data-type="num">메시지<span class="sort-arrow"></span></th></tr></thead>
<tbody>
%%TBODY%%
</tbody>
</table>
<div class="new-session-bar">
  <textarea id="newSessionInput" placeholder="새 세션을 시작할 메시지를 입력하세요... (Cmd+Enter로 전송)"></textarea>
  <button id="newSessionBtn" onclick="newSession()">+ 새 세션</button>
</div>
<script>
(function() {
  function timeAgo(date) {
    var now = new Date();
    var seconds = Math.floor((now - date) / 1000);
    if (seconds < 0) return '방금 전';
    if (seconds < 60) return seconds + '초 전';
    var minutes = Math.floor(seconds / 60);
    if (minutes < 60) return minutes + '분 전';
    var hours = Math.floor(minutes / 60);
    if (hours < 24) return hours + '시간 전';
    var days = Math.floor(hours / 24);
    if (days < 30) return days + '일 전';
    var months = Math.floor(days / 30);
    if (months < 12) return months + '개월 전';
    var years = Math.floor(days / 365);
    return years + '년 전';
  }
  document.querySelectorAll('.time-ago').forEach(function(el) {
    var d = new Date(el.dataset.time);
    if (!isNaN(d)) el.textContent = timeAgo(d);
  });
  document.querySelectorAll('a[data-sid]').forEach(function(a) {
    var saved = localStorage.getItem('title_' + a.dataset.sid);
    if (saved) {
      a.textContent = saved;
      var badge = document.createElement('span');
      badge.textContent = ' (수정됨)';
      badge.style.cssText = 'font-size:0.8em; color:var(--text-muted); font-weight:400;';
      a.appendChild(badge);
    }
  });

  var input = document.getElementById('searchInput');
  input.addEventListener('keydown', function(e) {
    if (e.key === 'Enter') window.goSearch();
  });
  window.goSearch = function() {
    var q = input.value.trim();
    if (q) window.location.href = 'search.html?q=' + encodeURIComponent(q);
  };

  window.newSession = function() {
    var msg = document.getElementById('newSessionInput').value.trim();
    if (!msg) { alert('시작 메시지를 입력하세요.'); return; }
    var btn = document.getElementById('newSessionBtn');
    btn.disabled = true;
    document.getElementById('newSessionInput').disabled = true;
    var dots = 0;
    var baseText = '생성 중';
    btn.textContent = baseText;
    var animInterval = setInterval(function() {
      dots = (dots + 1) % 4;
      btn.textContent = baseText + '.'.repeat(dots + 1);
    }, 500);
    fetch('/new-session?msg=' + encodeURIComponent(msg))
      .then(function(r) { return r.json(); })
      .then(function(data) {
        clearInterval(animInterval);
        if (data.status === 'ok') {
          btn.textContent = '세션 시작됨!';
          document.getElementById('newSessionInput').value = '';
          document.getElementById('newSessionInput').disabled = false;
          setTimeout(function() { btn.textContent = '+ 새 세션'; btn.disabled = false; }, 2000);
        } else {
          btn.textContent = '+ 새 세션';
          btn.disabled = false;
          document.getElementById('newSessionInput').disabled = false;
          alert('실패: ' + (data.message || ''));
        }
      })
      .catch(function() {
        clearInterval(animInterval);
        btn.textContent = '+ 새 세션';
        btn.disabled = false;
        document.getElementById('newSessionInput').disabled = false;
        alert('서버에 연결할 수 없습니다.');
      });
  };

  document.getElementById('newSessionInput').addEventListener('keydown', function(e) {
    if (e.key === 'Enter' && (e.metaKey || e.ctrlKey)) {
      e.preventDefault();
      window.newSession();
    }
  });

  document.querySelectorAll('.sid-cell').forEach(function(cell) {
    cell.style.cursor = 'pointer';
    cell.title = '클릭하여 복사';
    cell.addEventListener('click', function() {
      var sid = this.dataset.sid;
      var el = this;
      navigator.clipboard.writeText(sid).then(function() {
        var orig = el.textContent;
        el.textContent = '복사됨!';
        setTimeout(function() { el.textContent = orig; }, 5000);
      });
    });
  });

  document.querySelectorAll('#sessionTable tbody tr').forEach(function(row) {
    var sid = row.dataset.sid;
    var cell = row.querySelector('.start-cell');
    if (cell) {
      var btn = document.createElement('button');
      btn.className = 'start-btn';
      btn.textContent = '활성';
      btn.addEventListener('click', function(e) {
        e.preventDefault();
        startSession(sid, btn);
      });
      cell.appendChild(btn);

      var stopBtn = document.createElement('button');
      stopBtn.className = 'stop-btn';
      stopBtn.textContent = '중지';
      stopBtn.dataset.sid = sid;
      stopBtn.style.display = 'none';
      stopBtn.addEventListener('click', function(e) {
        e.preventDefault();
        stopSession(sid, stopBtn);
      });
      cell.appendChild(stopBtn);
    }
  });

  var _hiddenSet = new Set();

  // Read only: the hidden list is changed from a session page (toggleHideSession), which reads the
  // list fresh before saving. A failed read leaves nothing hidden here and saves nothing.
  fetch('/hidden')
    .then(function(r) { return r.ok ? r.json() : null; })
    .then(function(list) {
      if (!Array.isArray(list)) return;
      _hiddenSet = new Set(list);
      applyHiddenFilter();
    })
    .catch(function() {});

  function getHidden() { return _hiddenSet; }

  function applyHiddenFilter() {
    var hidden = getHidden();
    var showHidden = document.getElementById('showHidden').checked;
    var activeOnly = document.getElementById('activeOnly').checked;
    document.querySelectorAll('#sessionTable tbody tr').forEach(function(row) {
      var sid = row.dataset.sid;
      var isHidden = hidden.has(sid);
      var isActive = row.dataset.active === 'true';
      if (isHidden && !showHidden) {
        row.style.display = 'none';
      } else if (activeOnly && !isActive) {
        row.style.display = 'none';
      } else {
        row.style.display = '';
      }
      row.style.opacity = (isHidden && showHidden) ? '0.5' : '';
    });
  }

  applyHiddenFilter();

  document.getElementById('showHidden').addEventListener('change', applyHiddenFilter);

  function stopSession(sid, btn) {
    if (!confirm('이 세션을 중지할까요?')) return;
    btn.textContent = '중지 중...';
    btn.disabled = true;
    fetch('/stop/' + sid)
      .then(function(r) { return r.json(); })
      .then(function(data) {
        if (data.status === 'ok') {
          btn.textContent = '중지됨';
          btn.style.background = '#888';
          btn.style.color = '#fff';
          btn.style.borderColor = '#888';
          var row = btn.closest('tr');
          row.classList.add('inactive');
          row.dataset.active = '';
          var sb = row.querySelector('.stop-btn');
          if (sb) sb.style.display = 'none';
          var ab = row.querySelector('.start-btn');
          if (ab) { ab.style.display = ''; ab.textContent = '활성'; ab.disabled = false; }
        } else {
          // The session may still be running: let the user try again.
          btn.textContent = '중지';
          btn.disabled = false;
          alert('중지 실패: ' + (data.message || ''));
        }
      })
      .catch(function() {
        btn.textContent = '중지';
        btn.disabled = false;
        alert('서버에 연결할 수 없습니다.');
      });
  }

  function startSession(sid, btn) {
    btn.textContent = '시작 중...';
    btn.disabled = true;
    fetch('/start/' + sid)
      .then(function(r) { return r.json(); })
      .then(function(data) {
        if (data.status === 'ok') {
          btn.textContent = '활성됨';
          btn.style.background = 'var(--green, #788c5d)';
          btn.style.color = '#fff';
          btn.style.borderColor = 'var(--green, #788c5d)';
          var row = btn.closest('tr');
          row.classList.remove('inactive');
          row.dataset.active = 'true';
          btn.style.display = 'none';
          var sb = row.querySelector('.stop-btn');
          if (sb) sb.style.display = '';
        } else {
          // Nothing was started: let the user try again.
          btn.textContent = '활성';
          btn.disabled = false;
          alert('세션 시작 실패: ' + (data.message || ''));
        }
      })
      .catch(function() {
        btn.textContent = '활성';
        btn.disabled = false;
        alert('서버에 연결할 수 없습니다.');
      });
  }

  var _lastActiveJSON = '';

  function updateActiveStatus() {
    fetch('/active')
      // A failed check keeps what is shown (not "every session stopped").
      .then(function(r) { if (!r.ok) throw new Error('active'); return r.json(); })
      .then(function(activeMap) {
        var newJSON = JSON.stringify(activeMap);
        if (newJSON === _lastActiveJSON) return;
        _lastActiveJSON = newJSON;

        document.querySelectorAll('#sessionTable tbody tr').forEach(function(row) {
          var sid = row.dataset.sid;
          var info = activeMap[sid];
          if (info) {
            row.dataset.active = 'true';
            row.classList.remove('inactive');
            var sb = row.querySelector('.stop-btn');
            if (sb) sb.style.display = '';
            var ab = row.querySelector('.start-btn');
            if (ab) ab.style.display = 'none';
          } else {
            row.dataset.active = '';
            row.classList.add('inactive');
            var sb = row.querySelector('.stop-btn');
            if (sb) sb.style.display = 'none';
            var ab = row.querySelector('.start-btn');
            if (ab) ab.style.display = '';
          }
        });

        applyHiddenFilter();
      })
      .catch(function() {});
  }

  document.querySelectorAll('#sessionTable tbody tr').forEach(function(row) {
    row.classList.add('inactive');
  });
  updateActiveStatus();
  setInterval(updateActiveStatus, 5000);

  document.getElementById('activeOnly').addEventListener('change', applyHiddenFilter);

  document.addEventListener('visibilitychange', function() {
    if (document.visibilityState === 'visible') {
      updateActiveStatus();
      document.querySelectorAll('.time-ago').forEach(function(el) {
        var d = new Date(el.dataset.time);
        if (!isNaN(d)) el.textContent = timeAgo(d);
      });
    }
  });

  // One refresh request for the empty-list button and pull to refresh. Runs one at a time until the reload
  // (window.dashRefreshing) and gives up after 70 seconds — longer than the primary's 60-second conversion
  // and the secondary's 65-second proxy, so their own answer (ok / partial / error) arrives first.
  // report(d): d = the server's answer, or null when the server could not be reached, the answer was not
  // JSON, the limit passed, or the request could not even be started.
  window.dashRefresh = function(report) {
    if (window.dashRefreshing) return;
    window.dashRefreshing = true;
    var req;
    try {
      var ctl = new AbortController();
      setTimeout(function() { ctl.abort(); }, 70000);
      req = fetch('/refresh', { signal: ctl.signal }).then(function(r) { return r.json(); });
    } catch (e) {
      req = Promise.reject(e);
    }
    req.then(function(d) { report(d || null); }, function() { report(null); });
  };

  // Pull-to-refresh (for mobile home screen web apps)
  (function() {
    var startY = 0;
    var triggered = false;
    var indicator = document.createElement('div');
    indicator.style.cssText = 'position:fixed;top:0;left:0;right:0;text-align:center;padding:12px;background:var(--accent);color:#fff;font-size:0.85em;z-index:9999;transform:translateY(-100%);transition:transform 0.2s;';
    indicator.textContent = '당겨서 새로고침';
    document.body.appendChild(indicator);

    // window.dashRefreshing: a refresh is running (this gesture or the empty-list button) — further touches
    // must neither hide the bar with its failure message nor start a second conversion, until the reload.
    document.addEventListener('touchstart', function(e) {
      if (window.dashRefreshing) return;
      if (window.scrollY === 0) {
        startY = e.touches[0].clientY;
        triggered = false;
      }
    }, { passive: true });

    document.addEventListener('touchmove', function(e) {
      if (window.dashRefreshing || window.scrollY > 0) return;
      var diff = e.touches[0].clientY - startY;
      if (diff > 10 && diff <= 80) {
        indicator.style.transform = 'translateY(0)';
        indicator.textContent = '당겨서 새로고침';
        triggered = false;
      } else if (diff > 80) {
        // A fast first move can jump straight past 80px — slide the bar in here too.
        indicator.style.transform = 'translateY(0)';
        indicator.textContent = '놓으면 새로고침';
        triggered = true;
      }
    }, { passive: true });

    document.addEventListener('touchend', function() {
      if (window.dashRefreshing) return;
      if (triggered) {
        indicator.textContent = '갱신 중...';
        window.dashRefresh(function(d) {
          // 3 = some sessions failed (partial); anything else not ok = the refresh failed.
          var ok = d && d.status === 'ok';
          indicator.textContent = !d ? '서버에 연결할 수 없습니다.'
            : ok ? '완료' : (d.status === 'partial' ? '일부 세션 변환 실패' : '갱신 실패');
          setTimeout(function() {
            window.location.reload();
          }, ok ? 300 : 2000);
        });
      } else {
        indicator.style.transform = 'translateY(-100%)';
      }
      triggered = false;
    });
  })();

  // Table sorting
  var currentSort = { col: 3, asc: false };
  var tbody = document.querySelector('#sessionTable tbody');

  function parseDuration(s) {
    if (!s) return 0;
    var total = 0;
    var m;
    m = s.match(/(\\d+)d/); if (m) total += parseInt(m[1]) * 86400;
    m = s.match(/(\\d+)h/); if (m) total += parseInt(m[1]) * 3600;
    m = s.match(/(\\d+)m/); if (m) total += parseInt(m[1]) * 60;
    m = s.match(/(\\d+)s/); if (m) total += parseInt(m[1]);
    return total;
  }

  function sortTable(col, type) {
    var asc = currentSort.col === col ? !currentSort.asc : false;
    currentSort = { col: col, asc: asc };
    var rows = Array.from(tbody.querySelectorAll('tr'));
    rows.sort(function(a, b) {
      var cellA = a.children[col];
      var cellB = b.children[col];
      var va, vb;
      if (type === 'time') {
        va = cellA.dataset.time || '';
        vb = cellB.dataset.time || '';
      } else if (type === 'num') {
        va = parseInt(cellA.textContent) || 0;
        vb = parseInt(cellB.textContent) || 0;
        return asc ? va - vb : vb - va;
      } else if (type === 'duration') {
        va = parseDuration(cellA.textContent);
        vb = parseDuration(cellB.textContent);
        return asc ? va - vb : vb - va;
      } else {
        va = cellA.textContent.trim();
        vb = cellB.textContent.trim();
      }
      if (va < vb) return asc ? -1 : 1;
      if (va > vb) return asc ? 1 : -1;
      return 0;
    });
    rows.forEach(function(r) { tbody.appendChild(r); });
    document.querySelectorAll('th.sortable .sort-arrow').forEach(function(el) { el.textContent = ''; });
    var th = document.querySelector('th.sortable[data-col="' + col + '"] .sort-arrow');
    if (th) th.textContent = asc ? '\\u25B2' : '\\u25BC';
  }

  document.querySelectorAll('th.sortable').forEach(function(th) {
    th.addEventListener('click', function() {
      sortTable(parseInt(this.dataset.col), this.dataset.type);
    });
  });
})();
</script>
<script>
if ('serviceWorker' in navigator) {
  navigator.serviceWorker.register('/sw.js').catch(function() {});
}
</script>
</body>
</html>"""

    index_html = INDEX_TEMPLATE.replace('%%SESSION_COUNT%%', str(len(sessions))).replace('%%TBODY%%', tbody_content)
    index_html = localize_html(index_html)

    write_atomic(os.path.join(OUTPUT_DIR, 'index.html'), index_html)


def build_search_index(sessions):
    """Generate the search page with server-side search API."""

    search_html = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>대화 검색 - Claude Code</title>
<style>
  :root {
    --bg: #faf9f5;
    --surface: #fff;
    --surface2: #f0efe8;
    --text: #141413;
    --text-muted: #b0aea5;
    --border: #e8e6dc;
    --accent: #d97757;
    --accent-hover: #c4623f;
    --highlight: #fef3cd;
  }
  @media (prefers-color-scheme: dark) {
    :root {
      --bg: #141413;
      --surface: #1e1e1c;
      --surface2: #2a2a27;
      --text: #faf9f5;
      --text-muted: #b0aea5;
      --border: #2a2a27;
      --accent: #d97757;
      --accent-hover: #e8896b;
      --highlight: #4a3f20;
    }
  }
  * { margin: 0; padding: 0; box-sizing: border-box; }
  body {
    font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif;
    background: var(--bg);
    color: var(--text);
    line-height: 1.6;
    padding: 40px;
  }
  h1 { margin-bottom: 8px; }
  .nav { margin-bottom: 24px; }
  .nav a { color: var(--accent); text-decoration: none; font-size: 0.9em; }
  .nav a:hover { text-decoration: underline; }
  .search-box {
    width: 100%; max-width: 600px; padding: 12px 16px; font-size: 1em;
    border: 1px solid var(--border); border-radius: 8px;
    background: var(--surface); color: var(--text); margin-bottom: 24px; outline: none;
  }
  .search-box:focus { border-color: var(--accent); }
  .status { color: var(--text-muted); font-size: 0.9em; margin-bottom: 16px; }
  table { width: 100%; border-collapse: collapse; }
  th, td { text-align: left; padding: 10px 12px; border-bottom: 1px solid var(--border); }
  th {
    background: var(--accent); color: #fff; font-size: 0.75em;
    text-transform: uppercase; letter-spacing: 0.5px; white-space: nowrap;
  }
  td a { color: var(--accent); text-decoration: none; }
  td a:hover { text-decoration: underline; color: var(--accent-hover); }
  tr.result-row:hover { background: var(--surface); }
  td:nth-child(1) { max-width: 350px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  td:nth-child(2), td:nth-child(3) { font-size: 0.82em; white-space: nowrap; }
  td:nth-child(4) { font-size: 0.82em; white-space: nowrap; color: var(--text-muted); }
  td:nth-child(5) { font-size: 0.82em; text-align: center; }
  td:nth-child(6) { font-size: 0.82em; text-align: center; color: var(--accent); font-weight: 600; }
  .snippet-row td {
    padding: 8px 12px 14px; font-size: 0.85em; line-height: 1.5;
    color: var(--text-muted); border-bottom: 2px solid var(--border);
  }
  .snippet-row mark {
    background: var(--highlight); color: var(--text); padding: 1px 3px; border-radius: 2px;
  }
  @media (max-width: 768px) {
    body { padding: 16px; }
    td:nth-child(2), td:nth-child(3), td:nth-child(4) { display: none; }
    th:nth-child(2), th:nth-child(3), th:nth-child(4) { display: none; }
    td:nth-child(1) { max-width: 200px; }
  }
</style>
</head>
<body>
<h1>대화 검색</h1>
<div class="nav"><a href="index.html">&larr; 전체 목록</a></div>
<input type="text" class="search-box" id="searchInput" placeholder="검색어를 입력하세요 (2자 이상)..." autofocus>
<div class="status" id="status">검색어를 입력하세요 (2자 이상)</div>
<div id="results"></div>
<script>
function escapeHtml(s) {
  return s.replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;');
}
function timeAgo(date) {
  var now = new Date();
  var seconds = Math.floor((now - date) / 1000);
  if (seconds < 0) return '방금 전';
  if (seconds < 60) return seconds + '초 전';
  var minutes = Math.floor(seconds / 60);
  if (minutes < 60) return minutes + '분 전';
  var hours = Math.floor(minutes / 60);
  if (hours < 24) return hours + '시간 전';
  var days = Math.floor(hours / 24);
  if (days < 30) return days + '일 전';
  var months = Math.floor(days / 30);
  return months + '개월 전';
}
var debounceTimer;
document.getElementById('searchInput').addEventListener('input', function() {
  clearTimeout(debounceTimer);
  var q = this.value.trim();
  if (q.length < 2) {
    document.getElementById('results').innerHTML = '';
    document.getElementById('status').textContent = 'Enter a search query (2+ characters)';
    return;
  }
  document.getElementById('status').textContent = '검색 중...';
  debounceTimer = setTimeout(function() { doSearch(q); }, 300);
});
function doSearch(query) {
  fetch('/search?q=' + encodeURIComponent(query))
    .then(function(r) { return r.json(); })
    .then(function(matches) {
      var total = matches.reduce(function(a, b) { return a + b.count; }, 0);
      document.getElementById('status').textContent = matches.length + '개 세션에서 ' + total + '건 발견';
      var html = '<table><thead><tr><th>대화</th><th>시작</th><th>종료</th><th>지속</th><th>메시지</th><th>매칭</th></tr></thead><tbody>';
      matches.forEach(function(m) {
        var endIso = m.end_date ? m.end_date.replace(' ', 'T') + ':00+09:00' : '';
        var ago = endIso ? timeAgo(new Date(endIso)) : '';
        var snippet = escapeHtml(m.snippet);
        var ql = query.toLowerCase();
        var sl = snippet.toLowerCase();
        var idx = sl.indexOf(ql);
        if (idx !== -1) {
          snippet = snippet.substring(0, idx) + '<mark>' + snippet.substring(idx, idx + query.length) + '</mark>' + snippet.substring(idx + query.length);
        }
        html += '<tr class="result-row"><td><a href="' + m.id + '.html">' + escapeHtml(m.title) + '</a></td>';
        html += '<td>' + escapeHtml(m.start_date) + '</td><td>' + escapeHtml(m.end_date) + '</td>';
        html += '<td>' + escapeHtml(m.duration) + '</td><td>' + m.msg_count + '</td>';
        html += '<td>' + m.count + '</td></tr>';
        html += '<tr class="snippet-row"><td colspan="6">' + snippet + '</td></tr>';
      });
      html += '</tbody></table>';
      document.getElementById('results').innerHTML = html;
    })
    .catch(function() {
      document.getElementById('status').textContent = '검색 실패 - 서버에 연결할 수 없습니다';
    });
}
(function() {
  var params = new URLSearchParams(window.location.search);
  var q = params.get('q');
  if (q) {
    document.getElementById('searchInput').value = q;
    doSearch(q);
  }
})();
</script>
</body>
</html>"""

    search_html = localize_html(search_html)
    write_atomic(os.path.join(OUTPUT_DIR, 'search.html'), search_html)

    return []


EXIT_PARTIAL = 3   # main(): some sessions failed, the rest and the index were written


_SESSION_ID_RE = re.compile(r'^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$')

# The marker must open the page exactly as HTML_TEMPLATE writes it, so text an older
# converter placed further down (a title, a message) can never pass for one.
_PAGE_TOP_RE = re.compile(r'<!DOCTYPE html>\r?\n' + SKIP_MARKER_RE.pattern)
PAGE_HEAD_BYTES = 500


def is_session_page_name(filename):
    """True for '<uuid>.html', the only pages the format gate applies to."""
    return filename.endswith('.html') and bool(_SESSION_ID_RE.fullmatch(filename[:-5]))


def is_current_page(head):
    """True when a session page starts with a render-format marker >= RENDER_FORMAT.

    head = the first bytes (or text) of the page. Pages without it were built by an
    older converter, before conversation text was sanitized (format 2) or before images
    stopped loading by themselves (format 3); they must not be listed or served.
    Shared by collect_existing_sessions() and the server (active_server.py).
    """
    if isinstance(head, bytes):
        head = head[:PAGE_HEAD_BYTES].decode('ascii', errors='replace')
    m = _PAGE_TOP_RE.match(head[:PAGE_HEAD_BYTES])
    return bool(m) and int(m.group(2)) >= RENDER_FORMAT


def _read_head(path):
    with open(path, 'rb') as f:
        return f.read(PAGE_HEAD_BYTES)


def _read_until_meta(path, head_chars=16384):
    """A page's text from the start through the end of its meta line. The meta line comes after the
    title (twice), so a fixed-size read misses it on a page with a long manual title (a 2,000-character
    title pushes it past 10,000 characters): when the first part does not hold it, the rest is read too."""
    with open(path, 'r', encoding='utf-8') as f:
        text = f.read(head_chars)
        i = text.find('class="meta">')
        if i >= 0 and text.find('</div>', i) >= 0:
            return text
        return text + f.read()


# Old page structure (every converter since the first release writes messages this way).
_CONTAINER_OPEN = '<div class="container">\n'
_CONTAINER_CLOSE = '\n</div>\n<script>\nfunction copyText('
_MSG_SPLIT_RE = re.compile(r'(?:\A|</div></div>\n)<div class="message (user|assistant|system)">')
_MSG_PARTS_RE = re.compile(
    r'(?:<span class="timestamp">(\d{2}:\d{2}:\d{2})</span>)?'
    r'<div class="role">([^<]*)</div><div class="content">(.*)\Z', re.DOTALL)
_MD_DIV_RE = r'<div class="markdown-raw" data-md="([A-Za-z0-9+/]*={0,2})"></div>'
_TOOL_BLOCK_RE = r'<details class="tool-use"><summary>([^<]*)</summary><pre>([^<]*)</pre></details>'
_SEGMENT_RE = re.compile(_MD_DIV_RE + '|' + _TOOL_BLOCK_RE)
_META_RE = re.compile(
    r'(\d{4}-\d{2}-\d{2} \d{2}:\d{2}) &rarr; (\d{4}-\d{2}-\d{2} \d{2}:\d{2}|\d{2}:\d{2}) \([^)<]*\)'
    r' \| (\d+) messages')
_ROLE_LABELS = {'user': 'User', 'assistant': 'Claude', 'system': 'System'}


def _md_div(text):
    encoded = base64.b64encode(safe_text(text).encode('utf-8')).decode('ascii')
    return f'<div class="markdown-raw" data-md="{encoded}"></div>'


def _promote_content(body):
    """Rebuild one old message body without carrying any of its markup over.

    Kept: base64 markdown blocks (checked to decode), and tool blocks of the exact shape
    the converter writes (their text is unescaped and escaped again, so no tag survives).
    Everything else (the first converter put text containing <details or <pre> into the
    page as raw HTML) becomes base64 markdown, which the page sanitizes when rendering.
    """
    parts = []

    def add_text(text):
        text = text.strip('\n')
        if text.strip():
            parts.append(_md_div(text))

    pos = 0
    for m in _SEGMENT_RE.finditer(body):
        add_text(body[pos:m.start()])
        if m.group(1) is not None:
            base64.b64decode(m.group(1), validate=True).decode('utf-8')  # raises if damaged
            parts.append(m.group(0))
        else:
            parts.append(
                f'<details class="tool-use"><summary>{html.escape(html.unescape(m.group(2)))}</summary>'
                f'<pre>{html.escape(html.unescape(m.group(3)))}</pre></details>')
        pos = m.end()
    add_text(body[pos:])
    if not parts:
        raise ValueError('empty message')
    return '\n'.join(parts)


def promote_page(text, session_id):
    """Return the current-format page for an old page's text; raise ValueError if unsure.

    Only checked values move over: role (3 kinds), HH:MM:SS, the title (unescaped and
    escaped again), start/end/message count from the header (meta rebuilt by the current
    function), and message bodies through _promote_content(). The message count found
    must equal the one in the header. jsonl-size=0 makes the page rebuild from the JSONL
    if that ever shows up again.
    """
    text = text.replace('\r\n', '\n')   # a page written with Windows line endings
    tm = re.search(r'<title>([^<]*)</title>', text)
    mm = _META_RE.search(text)
    start = text.find(_CONTAINER_OPEN)
    end = text.rfind(_CONTAINER_CLOSE)
    if not tm or not mm or start < 0 or end < start:
        raise ValueError('unrecognized page layout')
    region = text[start + len(_CONTAINER_OPEN):end]
    pieces = _MSG_SPLIT_RE.split(region)
    if pieces[0] != '' or len(pieces) < 3:
        raise ValueError('no messages')
    # The split consumed the '</div></div>' closing every message but the last.
    if not pieces[-1].endswith('</div></div>'):
        raise ValueError('unterminated message')
    pieces[-1] = pieces[-1][:-len('</div></div>')]
    messages_html = []
    for role_class, rest in zip(pieces[1::2], pieces[2::2]):
        pm = _MSG_PARTS_RE.match(rest)
        if not pm:
            raise ValueError('unrecognized message')
        body = pm.group(3)
        time_html = f'<span class="timestamp">{pm.group(1)}</span>' if pm.group(1) else ''
        messages_html.append(
            f'<div class="message {role_class}">{time_html}'
            f'<div class="role">{_ROLE_LABELS[role_class]}</div>'
            f'<div class="content">{_promote_content(body)}</div></div>')
    msg_count = int(mm.group(3))
    if len(messages_html) != msg_count:
        raise ValueError(f'message count {len(messages_html)} != header {msg_count}')
    start_dt = datetime.strptime(mm.group(1), '%Y-%m-%d %H:%M').replace(tzinfo=LOCAL_TZ)
    end_s = mm.group(2) if len(mm.group(2)) > 5 else mm.group(1)[:11] + mm.group(2)
    end_dt = datetime.strptime(end_s, '%Y-%m-%d %H:%M').replace(tzinfo=LOCAL_TZ)
    title = html.unescape(tm.group(1)).replace('\n', ' ').replace('\r', ' ').strip() or session_id[:8]
    page = HTML_TEMPLATE.format(
        title=html.escape(title),
        session_id=session_id,
        jsonl_size=0,
        render_format=RENDER_FORMAT,
        title_mark='none',
        meta=build_session_meta_html(session_id, start_dt, end_dt, msg_count),
        damaged_note='',
        messages='\n'.join(messages_html))
    return localize_html(page)


def keep_original(path):
    """Keep the current bytes of an old-format page as <page>.legacy (or .legacy.N).

    The name is claimed atomically (hard link, or an exclusive create where links are not
    supported), so two runs never write into the same copy. A copy that already holds these
    exact bytes (same file, or same content) is reused, so a replace that keeps failing
    does not pile up copies run after run. Returns the copy's path.
    """
    n = 0
    while True:
        dest = path + '.legacy' + (f'.{n}' if n else '')
        if os.path.exists(dest):
            try:
                if os.path.samefile(path, dest) or filecmp.cmp(path, dest, shallow=False):
                    return dest
            except OSError:
                pass
            n += 1
            continue
        try:
            os.link(path, dest)
            return dest
        except FileExistsError:
            n += 1
        except OSError:
            # No hard links here: copy into a file created private (0600) and exclusive,
            # give it the original's mode only once complete, and drop it if copying fails.
            try:
                fd = os.open(dest, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            except FileExistsError:
                n += 1
                continue
            try:
                with os.fdopen(fd, 'wb') as out, open(path, 'rb') as src:
                    shutil.copyfileobj(src, out)
            except BaseException:
                try:
                    os.unlink(dest)   # only a copy this call left incomplete
                except OSError:
                    pass
                raise
            try:
                shutil.copystat(path, dest)
            except OSError:
                pass   # the copy is complete (and stays 0600): never drop it over metadata
            return dest


def promote_legacy_pages():
    """Rewrite every old-format session page in place; set aside the ones that cannot be.

    Runs after the JSONL rebuild, so what is left is pages whose source is gone (Claude
    Code deletes old transcripts) or failed to convert. Each is rebuilt by promote_page();
    the original is kept as <sid>.html.legacy (nothing is deleted). A page that cannot be
    promoted is renamed to .html.legacy, which the server never serves and the index
    never lists. Returns (promoted, failed).
    """
    promoted = failed = 0
    for eh in list_session_pages():
        name = os.path.basename(eh)
        try:
            if is_current_page(_read_head(eh)):
                continue
            with open(eh, 'r', encoding='utf-8') as f:
                page = promote_page(f.read(), name[:-5])
            mode = os.stat(eh).st_mode & 0o777
            fd, tmp_path = tempfile.mkstemp(dir=OUTPUT_DIR, prefix=f'.{name[:-5]}.', suffix='.html.tmp')
            try:
                with os.fdopen(fd, 'w', encoding='utf-8', newline='\n') as f:
                    f.write(page)
                os.chmod(tmp_path, mode)
                # Another run (cron, /refresh, /rename) may have rebuilt the page from its
                # JSONL meanwhile: then leave it. The window left is tiny, and losing it only
                # puts the promoted page back, which the next sweep rebuilds (jsonl-size=0).
                if is_current_page(_read_head(eh)):
                    continue
                keep_original(eh)
                os.replace(tmp_path, eh)
            finally:
                if os.path.exists(tmp_path):
                    os.unlink(tmp_path)
            promoted += 1
        except OSError as e:
            # A disk or permission error says nothing about the page: leave it in place
            # (not listed, not served) and try again next run.
            failed += 1
            print(f"  Old page could not be rewritten this run: {name}: {e}")
        except (ValueError, UnicodeDecodeError) as e:
            failed += 1
            print(f"  Old page could not be rewritten: {name}: {e}")
            try:
                if os.path.exists(eh) and not is_current_page(_read_head(eh)):
                    keep_original(eh)
                    os.unlink(eh)
            except OSError as e2:
                print(f"  Set-aside rename failed: {name}: {e2}")
    return promoted, failed


def list_session_pages():
    """Every '<uuid>.html' page in the output folder, sorted. A folder that cannot be listed raises:
    glob() reads such a folder as empty, and the index would then be rebuilt with no sessions."""
    return [os.path.join(OUTPUT_DIR, n) for n in sorted(os.listdir(OUTPUT_DIR)) if is_session_page_name(n)]


def collect_existing_sessions(stats=None):
    """Collect session metadata from existing HTML files.

    A page that cannot be read (permission, disk, not UTF-8) or whose title or meta cannot be found is
    left out of the list and counted in stats['unreadable'], so the caller can report a partial result;
    a page removed meanwhile is just left out."""
    sessions = []
    # Only '<uuid>.html' pages in the current format are listed: the server serves
    # nothing else (an old-format page waits for promote_legacy_pages()).
    for eh in list_session_pages():
        basename = Path(eh).stem
        try:
            if not is_current_page(_read_head(eh)):
                continue
            content = _read_until_meta(eh)
            title_match = re.search(r'<title>(.+?)</title>', content, re.DOTALL)
            meta_match = re.search(r'class="meta">(.+?)</div>', content, re.DOTALL)
            if not (title_match and meta_match):
                # A current-format page always has both: one without them is damaged, not "no session".
                raise ValueError('title or meta not found')
            meta_text = meta_match.group(1)
            parts = meta_text.split('|')

            time_part = parts[1].strip() if len(parts) > 1 else ''
            msg_count_match = re.search(r'(\d+) messages', meta_text)
            if not msg_count_match:
                raise ValueError('message count not found in meta')   # damaged, not "0 messages"
            msg_count = int(msg_count_match.group(1))

            arrow_match = re.search(r'(\d{4}-\d{2}-\d{2} \d{2}:\d{2})\s*(?:→|&rarr;)\s*(\d{4}-\d{2}-\d{2} \d{2}:\d{2}|\d{2}:\d{2})', time_part)
            if arrow_match:
                start_date = arrow_match.group(1)
                end_time = arrow_match.group(2)
                if re.match(r'^\d{2}:\d{2}$', end_time):
                    end_date = start_date[:10] + ' ' + end_time
                else:
                    end_date = end_time
                dur_match = re.search(r'\((.+?)\)', time_part)
                duration = dur_match.group(1) if dur_match else ''
            else:
                date_match = re.search(r'(\d{4}-\d{2}-\d{2} \d{2}:\d{2})', time_part)
                if not date_match:
                    raise ValueError('date not found in meta')   # damaged, not "no date"
                start_date = date_match.group(1)
                end_date = start_date
                duration = ''

            sessions.append({
                'session_id': basename,
                # <title> holds the escaped title; build_index escapes again.
                'title': html.unescape(title_match.group(1)),
                'start_date': start_date,
                'end_date': end_date,
                'duration': duration,
                'msg_count': msg_count,
                'path': eh
            })
        except FileNotFoundError:
            continue
        except Exception as e:
            # Not readable (permission, disk, not UTF-8) or damaged (no title or meta): either way the
            # session is missing from the list, so it is counted, never dropped silently.
            if stats is not None:
                stats['unreadable'] = stats.get('unreadable', 0) + 1
            print(f"  Page could not be read: {os.path.basename(eh)}: {type(e).__name__}")
    return sessions


def find_session_jsonls(projects_dir):
    """Every '<uuid>.jsonl' under projects_dir, subfolders included. Shared by the converter and the
    server's full-text search so both cover the same sessions (also when CLAUDE_PROJECTS_DIR points higher up).
    Only '<uuid>.jsonl' becomes a page: the index, the search and the server all accept '<uuid>.html' in
    this exact form and nothing else (subagent logs too)."""
    if not is_dir_strict(projects_dir):
        # A default folder that does not exist yet = fresh install, a normal empty result. A folder the user
        # chose that is gone (unmounted, moved, deleted) or anything that is not a folder is a failure —
        # otherwise cron reports success and search finds nothing while every session is missing. A folder
        # that cannot be reached (no permission, I/O error) raises in is_dir_strict, chosen or default.
        if lexists_strict(projects_dir) or projects_dir == designated_projects_dir():
            raise (NotADirectoryError if lexists_strict(projects_dir) else FileNotFoundError)(
                f"session folder is not available: {projects_dir}")
        return []
    def _raise(err):
        raise err   # an unreadable folder must not look like "no sessions" (search 0 hits / convert ok)
    found = []
    for root, dirs, files in os.walk(projects_dir, onerror=_raise):
        for fname in files:
            if fname.endswith('.jsonl') and is_session_page_name(fname[:-6] + '.html'):
                found.append(os.path.join(root, fname))
    return found


def main():
    # Look for the sessions before creating the output folder: when the output folder sits inside a chosen
    # session folder that has gone missing, makedirs would recreate it and the loss would read as "no sessions".
    jsonl_files = find_session_jsonls(PROJECTS_DIR)
    os.makedirs(OUTPUT_DIR, exist_ok=True)

    # --rename command
    if len(sys.argv) >= 4 and sys.argv[1] == '--rename':
        rename_sid = sys.argv[2]
        rename_title = sys.argv[3]
        summaries_cache = load_summaries()
        existing = summaries_cache.get(rename_sid, {})
        if isinstance(existing, str):
            existing = {'title': existing, 'msg_count': 0}
        existing['title'] = rename_title
        existing['manual'] = True
        existing.pop('resummary_pending', None)
        summaries_cache[rename_sid] = existing
        save_summaries(summaries_cache)
        matched = [f for f in jsonl_files if Path(f).stem == rename_sid]
        if matched:
            # The title is saved from here on: a failure while rebuilding the pages is a
            # partial result (3), not a failed rename.
            try:
                result = convert_session(matched[0], summaries_cache=summaries_cache)
                page_stats = {}
                if result:
                    all_sessions = collect_existing_sessions(page_stats)
                    all_sessions = [s for s in all_sessions if s['session_id'] != rename_sid]
                    all_sessions.append(result)
                    build_search_index(all_sessions)
                    build_index(all_sessions)
            except Exception as e:
                print(f"Updated summaries.json only: rebuilding the pages for {rename_sid} failed: {e}")
                return EXIT_PARTIAL
            if result:
                print(f"Renamed: \"{rename_title}\"")
                if page_stats.get('unreadable'):
                    # Exit 3 here means "title saved and this page rebuilt, but the list is missing pages"
                    # (the server's partial message covers both cases).
                    print(f"  {page_stats['unreadable']} other page(s) could not be read and are missing from the index")
                    return EXIT_PARTIAL
            else:
                # Nothing to show in the JSONL (empty, no displayable message): same as not found below
                print(f"Updated summaries.json only: {rename_sid} has no displayable messages; page not rebuilt")
                return EXIT_PARTIAL
        else:
            # The title is kept in summaries.json, but the page is not rebuilt now. If the session's JSONL is
            # outside the folder being converted (e.g. the shown folder changed), no later convert rebuilds it
            # either — so report a partial result instead of success (the server answers 'partial': title saved, page not).
            print(f"Updated summaries.json only: JSONL for {rename_sid} not found under {PROJECTS_DIR}; page not rebuilt")
            return EXIT_PARTIAL
        return

    force = False
    if len(sys.argv) > 1:
        if sys.argv[1] == '--force':
            force = True
        elif sys.argv[1] != '--rename':
            session_id = sys.argv[1]
            jsonl_files = [f for f in jsonl_files if session_id in os.path.basename(f)]
            force = True

    summaries_cache = load_summaries()
    initial_count = len(summaries_cache)

    converted = []
    skipped = 0
    failed = 0
    for jf in jsonl_files:
        sid = Path(jf).stem
        if sid.startswith('agent-'):
            continue

        if not force:
            html_path = os.path.join(OUTPUT_DIR, f"{sid}.html")
            if os.path.isfile(html_path):
                jsonl_size = os.path.getsize(jf)
                try:
                    # The marker sits on the second line of the page (see
                    # HTML_TEMPLATE), so a short read is enough.
                    with open(html_path, 'r', encoding='utf-8') as hf:
                        head = hf.read(500)
                    size_match = SKIP_MARKER_RE.search(head)
                    # Skip only when nothing that shapes the page changed: JSONL size,
                    # render format, and the cached summary title. A page built without
                    # a summary, or whose due re-summary failed, is retried while an API
                    # key is set (the API may have failed transiently); without a key it
                    # can never get one, so skip. A page marked 'notext' had nothing to
                    # summarize: it matches "no cached title" and is not retried until
                    # the JSONL grows.
                    page_mark = size_match.group(3) if size_match else None
                    entry = summaries_cache.get(sid)
                    cache_mark = title_mark(sid, summaries_cache)
                    retry_summary = os.environ.get('ANTHROPIC_API_KEY') and (
                        page_mark == 'none'
                        or (isinstance(entry, dict) and entry.get('resummary_pending')))
                    if (size_match and int(size_match.group(1)) == jsonl_size
                            and int(size_match.group(2)) == RENDER_FORMAT
                            and (page_mark == cache_mark
                                 or (page_mark == NO_TEXT_MARK and cache_mark == 'none'))
                            and not retry_summary):
                        skipped += 1
                        continue
                except Exception:
                    pass

        try:
            result = convert_session(jf, summaries_cache=summaries_cache)
            if result:
                converted.append(result)
                print(f"  Converted: {safe_text(result['title'][:50])}  ({result['start_date']} -> {result['end_date']})")
        except Exception as e:
            failed += 1
            print(f"  Error: {os.path.basename(jf)}: {e}")

    if skipped > 0:
        print(f"  Skipped {skipped} unchanged sessions")

    save_summaries(summaries_cache)
    new_count = len(summaries_cache) - initial_count
    if new_count > 0:
        print(f"  Generated {new_count} new summaries")

    promoted, promote_failed = promote_legacy_pages()
    if promoted:
        print(f"  Rewrote {promoted} old-format pages in the current format (originals kept as .html.legacy)")
    failed += promote_failed

    page_stats = {}
    all_sessions = collect_existing_sessions(page_stats)
    failed += page_stats.get('unreadable', 0)
    converted_ids = {s['session_id'] for s in converted}
    all_sessions = [s for s in all_sessions if s['session_id'] not in converted_ids]
    all_sessions.extend(converted)

    # 세션 유무와 무관하게 index.html·search.html 을 항상 쓴다(0건이면 빈 상태 안내 렌더).
    # 이전에는 all_sessions 가 있을 때만 생성해 0건 설치 직후 첫 접속이 404 였다.
    build_search_index(all_sessions)
    build_index(all_sessions)
    if all_sessions:
        print(f"\nIndex updated: {len(all_sessions)} sessions -> {OUTPUT_DIR}")
    else:
        print(f"\nNo sessions yet — empty-state index written -> {OUTPUT_DIR}")

    # Auto-invalidate the Service Worker cache whenever this script or sw.js
    # changes, so PWA users pick up the new version on next visit.
    update_sw_cache_name()

    # Every other session was still processed and the index is current; report the
    # failures through the exit code so cron-sweep sends /fail instead of success.
    # 3 = some sessions failed (install.sh warns and goes on); a crash exits 1.
    if failed:
        print(f"  {failed} session(s) failed to convert")
        return EXIT_PARTIAL
    return 0


def update_sw_cache_name():
    """Update sw.js CACHE_NAME to a hash of (this script + sw.js sans CACHE_NAME).

    Any code change to convert_session.py or sw.js produces a new cache name,
    forcing the Service Worker to refresh. No more manual version bumps.
    """
    import hashlib
    sw_path = os.path.join(OUTPUT_DIR, 'sw.js')
    if not os.path.isfile(sw_path):
        return
    with open(sw_path, 'r', encoding='utf-8') as f:
        content = f.read()
    sw_no_ver = re.sub(r"const CACHE_NAME\s*=\s*'[^']*';", '', content)
    try:
        src_bytes = open(__file__, 'rb').read()
    except Exception:
        src_bytes = b''
    h = hashlib.sha1(src_bytes + sw_no_ver.encode('utf-8')).hexdigest()[:10]
    new_content = re.sub(
        r"const CACHE_NAME\s*=\s*'[^']*';",
        f"const CACHE_NAME = 'claude-dashboard-{h}';",
        content
    )
    if new_content != content:
        with open(sw_path, 'w', encoding='utf-8') as f:
            f.write(new_content)
        print(f"sw.js CACHE_NAME -> claude-dashboard-{h}")


if __name__ == '__main__':
    sys.exit(main())
