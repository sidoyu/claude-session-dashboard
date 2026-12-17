#!/bin/bash
set -euo pipefail

# ─── Claude Code Session Dashboard Installer ───
#
# Usage:
#   ./install.sh          # 인터랙티브 모드 (사람이 직접 실행)
#   ./install.sh --auto   # 자동 모드 (Claude Code 등에서 실행)

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
SETTINGS_FILE="$HOME/.claude/settings.json"
CLAUDE_JSON="$HOME/.claude.json"
PLIST_NAME="com.claude.session-dashboard"
PLIST_PATH="$HOME/Library/LaunchAgents/${PLIST_NAME}.plist"
PORT=18080

# --auto 플래그 감지
AUTO_MODE=false
if [ "${1:-}" = "--auto" ]; then
    AUTO_MODE=true
fi

# 인터랙티브 입력 헬퍼 (--auto 모드에서는 기본값 사용)
ask() {
    local prompt="$1"
    local default="$2"
    if [ "$AUTO_MODE" = true ]; then
        echo "$default"
        return
    fi
    read -p "$prompt" answer
    echo "${answer:-$default}"
}

echo ""
echo "╔══════════════════════════════════════════════╗"
echo "║  Claude Code Session Dashboard — Installer   ║"
echo "╚══════════════════════════════════════════════╝"
echo ""

if [ "$AUTO_MODE" = true ]; then
    echo "  (자동 모드로 실행 중 — 모든 선택을 기본값으로 진행합니다)"
    echo ""
fi

# ─── 사전 확인 ───

# macOS 확인
if [ "$(uname)" != "Darwin" ]; then
    echo "❌ 이 도구는 macOS 전용입니다 (LaunchAgent, Terminal.app 연동)."
    echo "   세션 뷰어만 사용하려면 수동으로 실행하세요:"
    echo "   python3 convert_session.py && python3 active_server.py"
    exit 1
fi

# Python 3 확인
if ! command -v python3 &>/dev/null; then
    echo "❌ Python 3이 필요합니다."
    echo "   Homebrew: brew install python3"
    echo "   또는: https://www.python.org/downloads/"
    exit 1
fi

# Claude Code 설치 확인
if [ ! -d "$HOME/.claude" ]; then
    echo "❌ Claude Code가 설치되어 있지 않은 것 같습니다 (~/.claude 없음)."
    echo "   https://claude.ai/code 에서 설치 후 다시 시도해주세요."
    exit 1
fi

# 세션 존재 확인
PROJECTS_BASE="$HOME/.claude/projects"
if [ ! -d "$PROJECTS_BASE" ]; then
    echo "❌ Claude Code 세션 디렉토리를 찾을 수 없습니다: $PROJECTS_BASE"
    echo "   Claude Code를 한 번 이상 사용한 후 다시 시도해주세요."
    exit 1
fi

# 지정한 폴더는 실행한 위치 기준 절대 경로로 고정한다(아래 검사와 config.json 저장이 같은 값을 쓰게).
# '..' 는 글자로 지우지 않는다: 링크 뒤의 '..' 는 실제로는 다른 폴더를 가리킬 수 있다.
if [ -n "${CLAUDE_PROJECTS_DIR:-}" ]; then
    CLAUDE_PROJECTS_DIR=$(python3 -c 'import os, sys; p = os.path.expanduser(sys.argv[1]); print(p if os.path.isabs(p) else os.path.join(os.getcwd(), p))' "$CLAUDE_PROJECTS_DIR")
    export CLAUDE_PROJECTS_DIR
fi

# 변환기·서버와 같은 함수로 읽을 폴더와 세션 수를 센다(CLAUDE_PROJECTS_DIR → config.json "projects_dir"
# → 홈 세션 폴더 …). 사전 검사가 따로 세면 검사는 통과했는데 변환 대상은 비어 있을 수 있다.
# 경고(stderr)는 결과(stdout)와 섞지 않는다 — 결과 첫 줄은 숫자여야 한다.
PRECHECK_ERR="$(mktemp)"
PRECHECK_OUT=$(cd "$SCRIPT_DIR" && python3 -c '
import convert_session as c
c.load_config()   # config.json 은 환경값이 있어도 검사한다(아래에서 그 파일에 쓴다)
d = c.find_projects_dir()
print(len(c.find_session_jsonls(d)))
print(d)
' 2>"$PRECHECK_ERR") || PRECHECK_OUT=""
SESSION_COUNT=$(echo "$PRECHECK_OUT" | head -1)
SESSION_DIR=$(echo "$PRECHECK_OUT" | sed -n '2,$p')
case "$SESSION_COUNT" in
    ''|*[!0-9]*)
        echo "❌ 세션 폴더를 확인하지 못했습니다(config.json 또는 폴더 권한을 확인하세요):"
        tail -3 "$PRECHECK_ERR" | sed 's/^/   /'
        rm -f "$PRECHECK_ERR"
        exit 1 ;;
esac
rm -f "$PRECHECK_ERR"

if [ "$SESSION_COUNT" -eq 0 ]; then
    echo "⚠ 읽을 세션 폴더에 세션 로그 파일이 없습니다: $SESSION_DIR"
    echo "  Claude Code로 대화를 한 번 이상 한 후 다시 실행하거나, CLAUDE_PROJECTS_DIR 로 다른 폴더를 지정하세요."
    exit 1
fi

# LaunchAgents 디렉토리 확인
if [ ! -d "$HOME/Library/LaunchAgents" ]; then
    mkdir -p "$HOME/Library/LaunchAgents"
fi

echo "✓ macOS $(sw_vers -productVersion 2>/dev/null || echo '')"
echo "✓ Python 3: $(python3 --version 2>&1 | awk '{print $2}')"
echo "✓ Claude Code 세션: ${SESSION_COUNT}개 발견 (${SESSION_DIR})"
echo "✓ 설치 경로: $SCRIPT_DIR"

# 포트 충돌 확인
if lsof -i :${PORT} >/dev/null 2>&1; then
    EXISTING_PID=$(lsof -ti :${PORT} 2>/dev/null | head -1)
    EXISTING_CMD=$(ps -p "$EXISTING_PID" -o comm= 2>/dev/null || echo "unknown")
    echo ""
    echo "⚠ 포트 ${PORT}이 이미 사용 중입니다 (PID: ${EXISTING_PID}, ${EXISTING_CMD})"
    echo "  기존 대시보드 서버라면 자동으로 교체합니다."
    echo "  다른 프로세스라면 config.json에서 port를 변경하세요."
    CONFIRM=$(ask "  계속 진행할까요? (y/N): " "y")
    if [ "$CONFIRM" != "y" ] && [ "$CONFIRM" != "Y" ]; then
        echo "  설치를 취소합니다."
        exit 0
    fi
fi
echo ""

# ─── Step 1: 선택 설정 ───

echo "── Step 1/5: 설정"
echo ""

# --- 1a. ANTHROPIC_API_KEY ---
SAVED_API_KEY=""

echo "📌 AI 자동 요약 (선택)"
echo "   Anthropic API 키를 설정하면 세션 제목이 AI로 자동 요약됩니다."
echo "   없으면 첫 메시지가 제목으로 사용됩니다."
echo ""

if [ -n "${ANTHROPIC_API_KEY:-}" ]; then
    echo "  ✓ ANTHROPIC_API_KEY가 이미 환경변수에 설정되어 있습니다."
    SAVED_API_KEY="$ANTHROPIC_API_KEY"
else
    INPUT_API_KEY=$(ask "  Anthropic API 키 입력 (Enter로 건너뛰기): " "")
    if [ -n "$INPUT_API_KEY" ]; then
        export ANTHROPIC_API_KEY="$INPUT_API_KEY"
        SAVED_API_KEY="$INPUT_API_KEY"

        # 셸 프로파일에 영구 저장
        SHELL_PROFILE=""
        if [ -f "$HOME/.zshrc" ]; then
            SHELL_PROFILE="$HOME/.zshrc"
        elif [ -f "$HOME/.bashrc" ]; then
            SHELL_PROFILE="$HOME/.bashrc"
        elif [ -f "$HOME/.bash_profile" ]; then
            SHELL_PROFILE="$HOME/.bash_profile"
        fi

        if [ -n "$SHELL_PROFILE" ]; then
            if ! grep -q "ANTHROPIC_API_KEY" "$SHELL_PROFILE" 2>/dev/null; then
                echo "" >> "$SHELL_PROFILE"
                echo "# Claude Code Session Dashboard — AI 자동 요약" >> "$SHELL_PROFILE"
                echo "export ANTHROPIC_API_KEY=\"${INPUT_API_KEY}\"" >> "$SHELL_PROFILE"
                echo "  ✓ API 키를 ${SHELL_PROFILE}에 저장했습니다."
            else
                echo "  ✓ API 키가 이미 ${SHELL_PROFILE}에 있습니다. 현재 세션에만 적용합니다."
            fi
        else
            echo "  ⚠ 셸 프로파일을 찾을 수 없습니다. 현재 세션에만 적용됩니다."
        fi
    else
        echo "  → 건너뜁니다. 나중에 설정하려면:"
        echo "    export ANTHROPIC_API_KEY=sk-ant-..."
        echo "    python3 ${SCRIPT_DIR}/convert_session.py --force"
    fi
fi
echo ""

# --- 1b. Trust dialog 스킵 ---
echo "📌 Trust dialog 스킵 (선택)"
echo "   대시보드에서 새 세션을 시작할 때 'trust this folder' 확인창이 뜨면"
echo "   세션이 자동으로 진행되지 않습니다."
echo ""

TRUST_CONFIGURED=false

# 현재 상태 확인
HAS_TRUST="no"
HAS_SKIP="no"

if [ -f "$CLAUDE_JSON" ]; then
    HAS_TRUST=$(python3 -c "
import json
try:
    with open('$CLAUDE_JSON') as f:
        d = json.load(f)
    print('yes' if d.get('hasTrustDialogAccepted') else 'no')
except: print('no')
" 2>/dev/null)
fi

if [ -f "$SETTINGS_FILE" ]; then
    HAS_SKIP=$(python3 -c "
import json
try:
    with open('$SETTINGS_FILE') as f:
        d = json.load(f)
    print('yes' if d.get('skipDangerousModePermissionPrompt') else 'no')
except: print('no')
" 2>/dev/null)
fi

if [ "$HAS_TRUST" = "yes" ] && [ "$HAS_SKIP" = "yes" ]; then
    echo "  ✓ Trust dialog 스킵이 이미 설정되어 있습니다."
    TRUST_CONFIGURED=true
else
    # 전역 설정(모든 폴더의 trust 확인·위험 모드 확인 생략)을 바꾸므로 --auto 에서는
    # 켜지 않는다. 사람이 직접 실행할 때만 묻는다.
    echo "  ⚠ 켜면 두 가지 전역 설정이 바뀝니다: 폴더 trust 확인 생략(hasTrustDialogAccepted),"
    echo "     위험 모드 권한 확인 생략(skipDangerousModePermissionPrompt)."
    echo "     이 대시보드뿐 아니라 모든 폴더의 Claude Code 세션에 적용됩니다."
    if [ "$AUTO_MODE" = true ]; then
        TRUST_CONFIRM="n"
        echo "  → --auto 모드에서는 바꾸지 않습니다. 필요하면 ./install.sh 를 직접 실행하세요."
    else
        TRUST_CONFIRM=$(ask "  Trust dialog을 자동으로 건너뛸까요? (y/N): " "N")
    fi
    if [ "$TRUST_CONFIRM" = "y" ] || [ "$TRUST_CONFIRM" = "Y" ]; then
        # 두 전역 파일을 모두 읽어 검증한 뒤에만 쓴다. 하나라도 읽지 못하면 아무것도 바꾸지 않고
        # 중단한다(빈 객체로 덮어쓰거나 한쪽만 바뀐 채 남지 않게). 쓰기는 임시 파일 → 교체.
        mkdir -p "$(dirname "$SETTINGS_FILE")"
        python3 - "$CLAUDE_JSON" "$HAS_TRUST" "$SETTINGS_FILE" "$HAS_SKIP" <<'PYEOF' || { echo "  ✗ 전역 설정 파일을 읽거나 쓰지 못해 중단합니다(바꾸기 전 상태로 두었습니다 · 되돌리지 못한 파일이 있으면 바로 위에 적었습니다)." >&2; exit 1; }
import json, os, shutil, sys, tempfile
claude_json, has_trust, settings_file, has_skip = sys.argv[1:5]
plan = []   # (path, key) to set to True
if has_trust != 'yes':
    plan.append((claude_json, 'hasTrustDialogAccepted'))
if has_skip != 'yes':
    plan.append((settings_file, 'skipDangerousModePermissionPrompt'))
staged = []   # (temp, real path, original bytes or None)
backups = {}  # real path -> complete, verified copy of its original bytes (written before any swap)
swapped = []  # (real path, original bytes or None) already replaced
keep = set()  # backups to leave on disk (a rollback could not use them)
try:
    for path, key in plan:
        # A settings file kept as a symlink (dotfiles) stays a link: write its target.
        real = os.path.realpath(path)
        orig = None
        if os.path.exists(real):
            with open(real, 'rb') as f:
                orig = f.read()
            d = json.loads(orig.decode('utf-8'))
            if not isinstance(d, dict):
                sys.exit(f"not a JSON object: {path}")
        else:
            d = {}
        d[key] = True
        fd, tmp = tempfile.mkstemp(dir=os.path.dirname(real), prefix='.cc-dash-')
        staged.append((tmp, real, orig))   # registered first: removed below whatever fails next
        with os.fdopen(fd, 'w', encoding='utf-8') as f:
            json.dump(d, f, indent=2, ensure_ascii=False)
            f.write('\n')
        if orig is not None:
            shutil.copymode(real, tmp)
            # The copy a rollback would put back, written and read back before anything is
            # swapped: if it cannot be made whole, nothing is changed.
            fd, bk = tempfile.mkstemp(dir=os.path.dirname(real), prefix='.cc-dash-orig-')
            backups[real] = bk
            with os.fdopen(fd, 'wb') as f:
                f.write(orig)
            shutil.copymode(real, bk)
            with open(bk, 'rb') as f:
                if f.read() != orig:
                    raise OSError(f"could not verify the rollback copy of {real}")
    # Every file read and written to its temp copy: now swap them in together. If a later
    # swap fails, put the earlier files back so the two never end up half changed.
    for tmp, real, orig in staged:
        os.replace(tmp, real)
        swapped.append((real, orig))
except BaseException:
    for real, orig in reversed(swapped):
        try:
            if orig is None:
                os.unlink(real)
            else:
                os.replace(backups[real], real)
                del backups[real]   # moved back into place: nothing left to clean up
        except OSError as e:
            print(f"  ✗ 되돌리지 못했습니다 — {real} 는 바뀐 채 남았습니다: {e}", file=sys.stderr)
            if real in backups:
                keep.add(backups[real])
                print(f"    원래 내용(확인한 사본)은 {backups[real]} 에 남겨 두었습니다.", file=sys.stderr)
    raise
finally:
    for tmp in [t for t, _, _ in staged] + [b for b in backups.values() if b not in keep]:
        try:
            os.unlink(tmp)
        except OSError:
            pass
PYEOF

        echo "  ✓ Trust dialog 스킵 설정 완료"
        TRUST_CONFIGURED=true
    else
        echo "  → 건너뜁니다."
    fi
fi
echo ""

# --- 1c. 외부 접속 안내 ---
echo "📌 외부 접속 (폰/노트북에서 접속하기)"
echo "   이 대시보드의 핵심 기능은 외부 기기에서의 원격 접속입니다."
echo "   같은 Wi-Fi가 아닌 외부에서 접속하려면 VPN이 필요합니다."
echo ""

TS_IP=""
LOCAL_IP=$(ipconfig getifaddr en0 2>/dev/null || echo "")

if command -v tailscale &>/dev/null; then
    TS_IP=$(tailscale ip -4 2>/dev/null || echo "")
    if [ -n "$TS_IP" ]; then
        echo "  ✓ Tailscale 감지됨: ${TS_IP}"
        echo "    외부에서 접속 주소: http://${TS_IP}:${PORT}"
    else
        echo "  ⚠ Tailscale이 설치되어 있지만 연결되지 않았습니다."
        echo "    tailscale up 으로 연결 후 외부에서 접속할 수 있습니다."
    fi
else
    if [ -n "$LOCAL_IP" ]; then
        echo "  같은 네트워크에서의 접속: http://${LOCAL_IP}:${PORT}"
    fi
    echo ""
    echo "  외부(카페, 이동 중 등)에서도 접속하려면 Tailscale(무료 VPN)을 추천합니다:"
    echo "    1. https://tailscale.com 에서 계정 생성"
    echo "    2. 이 맥과 폰/노트북 모두에 Tailscale 설치"
    echo "    3. 양쪽에서 로그인하면 자동으로 VPN 연결"
    echo "    4. Tailscale IP로 어디서든 접속 가능"
fi
echo ""

# --- 1d. 세션 폴더 지정 저장 ---
# CLAUDE_PROJECTS_DIR 는 이 설치 셸에만 있고 cron·LaunchAgent 에는 전달되지 않는다. 그대로 두면
# 설치 때 변환한 폴더와 자동 실행이 읽는 폴더가 갈린다. 그래서 config.json "projects_dir" 한 곳에
# 적고, 변환기·서버는 환경값이 없을 때 그 값을 읽는다(convert_session.find_projects_dir).
if [ -n "${CLAUDE_PROJECTS_DIR:-}" ]; then
    python3 - "$SCRIPT_DIR/config.json" "$CLAUDE_PROJECTS_DIR" <<'PYEOF' || { echo "  ✗ config.json 에 세션 폴더를 적지 못해 중단합니다(파일은 바꾸지 않았습니다)." >&2; exit 1; }
import json, os, shutil, sys, tempfile
path, value = sys.argv[1:3]
try:
    os.lstat(path)
    exists = True
except FileNotFoundError:
    exists = False
cfg = {}
if exists:
    # 원래 경로로 연다: 깨진·순환 링크나 폴더면 여기서 실패하고 아무것도 쓰지 않는다.
    with open(path, encoding='utf-8') as f:
        cfg = json.load(f)
    if not isinstance(cfg, dict):
        sys.exit(f"not a JSON object: {path}")
# 링크로 둔 설정 파일(dotfiles)은 링크를 유지하고 실제 파일을 바꾼다.
real = os.path.realpath(path) if exists else path
if cfg.get('projects_dir') == value:
    print(f"  ✓ 세션 폴더 지정이 이미 config.json 에 있습니다: {value}")
    sys.exit(0)
cfg['projects_dir'] = value
fd, tmp = tempfile.mkstemp(dir=os.path.dirname(real), prefix='.config.', suffix='.json.tmp')
try:
    with os.fdopen(fd, 'w', encoding='utf-8') as f:
        json.dump(cfg, f, indent=2, ensure_ascii=False)
        f.write('\n')
    if exists:
        shutil.copymode(real, tmp)
    os.replace(tmp, real)
except BaseException:
    try:
        os.unlink(tmp)
    except OSError:
        pass
    raise
print(f"  ✓ 세션 폴더 지정을 config.json(projects_dir)에 적었습니다: {value}")
print("    자동 실행(cron·LaunchAgent)도 이 폴더를 읽습니다.")
PYEOF
    echo ""
fi

# ─── Step 2: 세션 변환 ───

echo "── Step 2/5: 세션을 HTML로 변환 중..."
CONVERT_RC=0
python3 "$SCRIPT_DIR/convert_session.py" --force || CONVERT_RC=$?
if [ "$CONVERT_RC" -eq 3 ]; then
    # 3 = 일부 세션만 실패(나머지 페이지와 목록은 만들어짐) — 설치는 계속한다.
    echo "  ⚠ 일부 세션을 변환하지 못했습니다(위 Error 줄). 나머지는 정상이라 설치를 계속합니다."
elif [ "$CONVERT_RC" -ne 0 ]; then
    echo "❌ 세션 변환에 실패했습니다."
    echo "   python3 $SCRIPT_DIR/convert_session.py --force 를 직접 실행해보세요."
    if [ -n "${CLAUDE_PROJECTS_DIR:-}" ]; then
        echo "   config.json 의 projects_dir 는 이미 바뀐 채로 남아 있습니다(이미 설치된 cron·서버도 이 폴더를 읽습니다)."
    fi
    exit 1
fi
echo ""

# ─── Step 3: cron sweep 등록 ───
#
# Stop hook 대신 1분 cron sweep으로 변환 트리거.
# 이유: Stop hook이 JSONL 마지막 라인 flush 전에 발화하는 race condition이 있어
# 종결 메시지가 HTML에서 누락되는 사고 발생. cron sweep + data-jsonl-size 비교로
# 변경분만 변환하여 race를 근본 회피한다.

echo "── Step 3/5: cron sweep 등록 (1분 주기)..."

CRON_LINE="* * * * * ${SCRIPT_DIR}/cron-sweep.sh"
CRON_TAG="# claude-session-dashboard cron sweep"

# 기존 Stop hook이 등록되어 있으면 정리 (구버전에서 마이그레이션)
LEGACY_HOOK_COMMAND="python3 ${SCRIPT_DIR}/convert_session.py"
if [ -f "$SETTINGS_FILE" ]; then
    python3 << PYEOF
import json
settings_path = "$SETTINGS_FILE"
legacy = "$LEGACY_HOOK_COMMAND"
try:
    with open(settings_path, 'r', encoding='utf-8') as f:
        settings = json.load(f)
except Exception:
    settings = {}
stop_hooks = settings.get('hooks', {}).get('Stop', [])
new_hooks = []
removed = False
for entry in stop_hooks:
    if isinstance(entry, dict) and 'hooks' in entry:
        filtered = [h for h in entry['hooks'] if h.get('command', '') != legacy]
        if len(filtered) != len(entry['hooks']):
            removed = True
        if filtered:
            entry['hooks'] = filtered
            new_hooks.append(entry)
    elif isinstance(entry, dict) and entry.get('command', '') == legacy:
        removed = True
        continue
    else:
        new_hooks.append(entry)
if removed:
    settings.setdefault('hooks', {})['Stop'] = new_hooks
    with open(settings_path, 'w', encoding='utf-8') as f:
        json.dump(settings, f, indent=2, ensure_ascii=False)
    print("  ✓ 구버전 Stop hook 제거 (cron sweep으로 대체)")
PYEOF
fi

# 현재 crontab 가져와서 중복 검사 후 append
CURRENT_CRON="$(crontab -l 2>/dev/null || true)"
if echo "$CURRENT_CRON" | grep -Fq "$CRON_LINE"; then
    echo "  cron entry가 이미 등록되어 있습니다. 건너뜁니다."
else
    {
        echo "$CURRENT_CRON"
        echo ""
        echo "$CRON_TAG"
        echo "$CRON_LINE"
    } | crontab -
    echo "  ✓ cron sweep 등록 완료 (1분 주기)"
fi
echo ""

# ─── Step 4: LaunchAgent 등록 ───

echo "── Step 4/5: LaunchAgent 등록 (서버 자동 시작)..."

# 기존 것이 있으면 먼저 제거
if launchctl list 2>/dev/null | grep -q "$PLIST_NAME"; then
    launchctl unload "$PLIST_PATH" 2>/dev/null || true
    sleep 1
fi

# API 키가 있으면 LaunchAgent 환경변수에 포함
ENV_SECTION=""
EFFECTIVE_API_KEY="${SAVED_API_KEY:-${ANTHROPIC_API_KEY:-}}"
if [ -n "$EFFECTIVE_API_KEY" ]; then
    ENV_SECTION="    <key>EnvironmentVariables</key>
    <dict>
        <key>ANTHROPIC_API_KEY</key>
        <string>${EFFECTIVE_API_KEY}</string>
    </dict>"
fi

cat > "$PLIST_PATH" << PLISTEOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>Label</key>
    <string>${PLIST_NAME}</string>
    <key>ProgramArguments</key>
    <array>
        <string>/usr/bin/python3</string>
        <string>${SCRIPT_DIR}/active_server.py</string>
    </array>
    <key>RunAtLoad</key>
    <true/>
    <key>KeepAlive</key>
    <true/>
    <key>WorkingDirectory</key>
    <string>${SCRIPT_DIR}</string>
    <key>StandardOutPath</key>
    <string>${SCRIPT_DIR}/server.log</string>
    <key>StandardErrorPath</key>
    <string>${SCRIPT_DIR}/server.log</string>
${ENV_SECTION}
</dict>
</plist>
PLISTEOF

if ! launchctl load "$PLIST_PATH" 2>/dev/null; then
    echo "  ⚠ LaunchAgent 로드에 실패했습니다."
    echo "    수동으로 서버를 시작하세요: python3 ${SCRIPT_DIR}/active_server.py"
else
    sleep 2
    if curl -s "http://localhost:${PORT}/whoami" >/dev/null 2>&1; then
        echo "  ✓ 서버 시작됨: http://localhost:${PORT}"
    else
        echo "  ⚠ 서버가 아직 시작되지 않았을 수 있습니다."
        echo "    로그 확인: cat ${SCRIPT_DIR}/server.log"
    fi
fi
echo ""

# ─── Step 5: 완료 ───

echo "── Step 5/5: 브라우저 열기..."
open "http://localhost:${PORT}" 2>/dev/null || true

echo ""
echo "╔══════════════════════════════════════════════════════╗"
echo "║  ✅ 설치 완료!                                       ║"
echo "╠══════════════════════════════════════════════════════╣"
echo "║                                                      ║"
echo "║  대시보드: http://localhost:${PORT}                    ║"
echo "║                                                      ║"
echo "║  ✓ 서버는 로그인 시 자동으로 시작됩니다               ║"
echo "║  ✓ 세션 종료 시 HTML이 자동으로 갱신됩니다            ║"

if [ -n "$EFFECTIVE_API_KEY" ]; then
echo "║  ✓ AI 자동 요약 활성화됨                              ║"
fi

if [ "$TRUST_CONFIGURED" = true ]; then
echo "║  ✓ Trust dialog 자동 스킵 설정됨                      ║"
fi

echo "║                                                      ║"
echo "║  제거: ./uninstall.sh                                ║"
echo "╚══════════════════════════════════════════════════════╝"
echo ""

# 접속 주소 안내
echo "💡 다른 기기에서 접속:"
if [ -n "$TS_IP" ]; then
    echo "   외부 (VPN):     http://${TS_IP}:${PORT}"
fi
if [ -n "$LOCAL_IP" ]; then
    echo "   같은 네트워크:  http://${LOCAL_IP}:${PORT}"
fi
echo ""
