#!/bin/bash
set -euo pipefail

repo_root=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
test_root=$(mktemp -d)
trap 'rm -rf "$test_root"' EXIT

export HOME="$test_root/home"
export ZDOTDIR="$HOME"
# launchctl binds to the login session, so letting the installer load agents
# here would unload the real ones and point them at this temp HOME.
export STATUSLINE_SKIP_AGENTS=1
mkdir -p "$HOME/.local/bin" "$HOME/.local/share/claude/versions"
cat > "$HOME/.local/share/claude/versions/2.0.0" <<'EOF'
#!/bin/sh
printf 'native %s\n' "$*"
EOF
chmod 755 "$HOME/.local/share/claude/versions/2.0.0"
ln -s "$HOME/.local/share/claude/versions/2.0.0" "$HOME/.local/bin/claude"

"$repo_root/install-account-router.sh"
touch -t 200001010000 "$HOME/.zshrc"
"$repo_root/install-account-router.sh"
# A reinstall over a zshrc that has both lines does not write it, not even its time.
[ "$(python3 -c 'import os, sys; print(int(os.stat(sys.argv[1]).st_mtime))' "$HOME/.zshrc")" = \
  "$(python3 -c 'import datetime, sys; print(int(datetime.datetime(2000, 1, 1).timestamp()))')" ]

[ "$(readlink "$HOME/.local/bin/accounts")" = "$HOME/.local/lib/statusline/accounts.py" ]
[ "$(readlink "$HOME/.local/bin/claude-router")" = "$HOME/.local/lib/statusline/claude-router.py" ]
[ "$(readlink "$HOME/.accounts/bin/claude")" = "$HOME/.local/bin/claude-supervised" ]
[ "$(readlink "$HOME/.local/bin/codex-accounts")" = "$HOME/.local/lib/statusline/codex_accounts.py" ]
[ "$(readlink "$HOME/.local/bin/codex-guard")" = "$HOME/.local/lib/statusline/codex_guard.py" ]
[ "$(readlink "$HOME/.local/bin/codex-router")" = "$HOME/.local/lib/statusline/codex-router.py" ]
[ "$(readlink "$HOME/.local/bin/codex-account-session")" = "$HOME/.local/lib/statusline/codex-account-session.py" ]
[ "$(readlink "$HOME/.local/bin/jobs-publish")" = "$HOME/.local/lib/statusline/remote_jobs.py" ]
[ "$(readlink "$HOME/.local/bin/lane-own")" = "$HOME/.local/lib/statusline/lane_ownership.py" ]
[ "$(readlink "$HOME/.codex-accounts/bin/codex")" = "$HOME/.local/bin/codex-supervised" ]
[ ! -L "$HOME/.local/bin/claude" ]
grep -q claude-router "$HOME/.local/bin/claude"
[ "$(grep -Fxc 'export PATH="$HOME/.accounts/bin:$PATH"' "$HOME/.zshrc")" -eq 1 ]
[ "$(grep -Fxc 'export PATH="$HOME/.codex-accounts/bin:$PATH"' "$HOME/.zshrc")" -eq 1 ]

output=$(
    CLAUDE_CONFIG_DIR="$HOME/.claude" \
        PATH="$HOME/.accounts/bin:$HOME/.local/bin:/usr/bin:/bin" \
        sh -c 'command -v claude; claude --version'
)
printf '%s\n' "$output" | grep -Fx "$HOME/.accounts/bin/claude"
printf '%s\n' "$output" | grep -Fx 'native --version'

mkdir -p "$test_root/native"
cat > "$test_root/native/codex" <<'EOF'
#!/bin/sh
printf 'codex-native %s\n' "$*"
EOF
chmod 755 "$test_root/native/codex"
codex_output=$(
    CODEX_REAL_BIN="$test_root/native/codex" \
        PATH="$HOME/.codex-accounts/bin:$HOME/.local/bin:/usr/bin:/bin" \
        codex --version
)
[ "$codex_output" = "codex-native --version" ]

mkdir -p "$test_root/bin"
printf '#!/bin/sh\nexit 0\n' > "$test_root/bin/launchctl"
chmod 755 "$test_root/bin/launchctl"
PATH="$test_root/bin:$PATH" "$repo_root/macos/launchd/install-accounts-poll.sh"

python3 - "$HOME/Library/LaunchAgents/com.claude-accounts-poll.plist" \
    "$HOME/.local/bin/accounts" <<'PY'
import plistlib
import shutil
import sys

with open(sys.argv[1], "rb") as handle:
    plist = plistlib.load(handle)
assert plist["ProgramArguments"][0] == sys.argv[2]
assert plist["StartInterval"] == 60
assert shutil.which("accounts", path=plist["EnvironmentVariables"]["PATH"]) == sys.argv[2]
PY

# Persistent= only serves OnCalendar=; a stamp left from before a reboot stops OnBootSec= from ever firing.
if grep -l '^Persistent=true' "$repo_root"/linux/systemd/*.timer.template; then
    echo "FAIL: a Linux timer template sets Persistent=true" >&2
    exit 1
fi
