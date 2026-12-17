#!/bin/bash
set -e

# ─── Claude Code Session Dashboard Uninstaller ───

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
SETTINGS_FILE="$HOME/.claude/settings.json"
PLIST_NAME="com.claude.session-dashboard"
PLIST_PATH="$HOME/Library/LaunchAgents/${PLIST_NAME}.plist"

echo ""
echo "Claude Code Session Dashboard — 제거"
echo ""

# ─── 1. LaunchAgent 제거 ───

if [ -f "$PLIST_PATH" ]; then
    echo "  LaunchAgent 제거 중..."
    launchctl unload "$PLIST_PATH" 2>/dev/null || true
    rm -f "$PLIST_PATH"
    echo "  ✓ LaunchAgent 제거됨"
else
    echo "  LaunchAgent 없음 (건너뜀)"
fi

# ─── 2. cron sweep 제거 ───

CRON_LINE="* * * * * ${SCRIPT_DIR}/cron-sweep.sh"
CRON_TAG="# claude-session-dashboard cron sweep"
CURRENT_CRON="$(crontab -l 2>/dev/null || true)"

if echo "$CURRENT_CRON" | grep -Fq "$CRON_LINE"; then
    echo "  cron entry 제거 중..."
    echo "$CURRENT_CRON" | grep -Fv "$CRON_LINE" | grep -Fv "$CRON_TAG" | crontab -
    echo "  ✓ cron sweep 제거됨"
else
    echo "  cron entry 없음 (건너뜀)"
fi

# ─── 2b. 구버전 Stop Hook 제거 (마이그레이션 호환) ───

if [ -f "$SETTINGS_FILE" ]; then
    HOOK_COMMAND="python3 ${SCRIPT_DIR}/convert_session.py"

    python3 << PYEOF
import json

settings_path = "$SETTINGS_FILE"
hook_command = "$HOOK_COMMAND"

with open(settings_path, 'r', encoding='utf-8') as f:
    settings = json.load(f)

stop_hooks = settings.get('hooks', {}).get('Stop', [])
original_count = len(stop_hooks)

new_hooks = []
for entry in stop_hooks:
    if isinstance(entry, dict) and 'hooks' in entry:
        filtered = [h for h in entry['hooks'] if h.get('command', '') != hook_command]
        if filtered:
            entry['hooks'] = filtered
            new_hooks.append(entry)
    elif isinstance(entry, dict) and entry.get('command', '') == hook_command:
        continue
    else:
        new_hooks.append(entry)

if len(new_hooks) != original_count:
    settings['hooks']['Stop'] = new_hooks
    with open(settings_path, 'w', encoding='utf-8') as f:
        json.dump(settings, f, indent=2, ensure_ascii=False)
    print("  ✓ 구버전 Stop hook 제거됨")
PYEOF
fi

# ─── 3. 생성된 파일 정리 ───

echo "  생성된 HTML 파일 정리 중..."
rm -f "$SCRIPT_DIR"/*.html
rm -f "$SCRIPT_DIR"/*.html.tmp "$SCRIPT_DIR"/.*.html.tmp   # 변환 임시 파일은 점으로 시작한다
# *.html.legacy* (치워 둔 옛 페이지 원본)는 지우지 않는다 — 유일한 기록일 수 있다. 아래 폴더 삭제 안내로 함께 정리된다.
rm -f "$SCRIPT_DIR"/summaries.json "$SCRIPT_DIR"/.summaries.*.json.tmp "$SCRIPT_DIR"/.summaries.lock
rm -f "$SCRIPT_DIR"/hidden_sessions.json "$SCRIPT_DIR"/.hidden_sessions.*.json.tmp
rm -f "$SCRIPT_DIR"/search_index.json
rm -f "$SCRIPT_DIR"/server.log
rm -f "$SCRIPT_DIR"/config.json "$SCRIPT_DIR"/.config.*.json.tmp
rm -f "$SCRIPT_DIR"/cron.log "$SCRIPT_DIR"/cron.log.*
# 요청 로그(회전본 포함): 옛 버전은 질의 문자열(프롬프트·제목·검색어)까지 남겼다.
rm -f "$SCRIPT_DIR"/active_server.log "$SCRIPT_DIR"/active_server.log.*
echo "  ✓ 생성 파일 정리됨"

echo ""
echo "ℹ 설치 때 Trust dialog 스킵을 켰다면 아래 전역 설정은 그대로 남아 있습니다(다른 도구가 쓸 수 있어 자동으로 지우지 않습니다)."
echo "   되돌리려면 두 값을 지우거나 false 로 바꾸세요:"
echo "   - ~/.claude.json            : hasTrustDialogAccepted"
echo "   - ~/.claude/settings.json   : skipDangerousModePermissionPrompt"
echo ""
echo "✅ 제거 완료. 이 디렉토리(${SCRIPT_DIR})는 수동으로 삭제하세요:"
echo "   rm -rf ${SCRIPT_DIR}"
echo ""
