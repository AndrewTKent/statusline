#!/usr/bin/env bash
set -euo pipefail
# A supervised session exports the routed account; the renders below must not inherit it.
unset ACCOUNTS_ROUTED_LABEL ACCOUNTS_ROUTED_EMAIL ACCOUNTS_ROUTED_ORG_UUID ACCOUNTS_POLICY_SCOPE ACCOUNTS_ROUTER_STATE

ROOT=$(cd "$(dirname "$0")/.." && pwd)
SANDBOX=$(mktemp -d)
trap 'rm -rf "$SANDBOX"' EXIT
TEST_HOME="$SANDBOX/home"
TEST_TMP="$SANDBOX/tmp/claude"
STUBS="$SANDBOX/stubs"
WORKTREE="$SANDBOX/worktrees/metrics-pane"
mkdir -p "$TEST_HOME/.claude" "$TEST_HOME/.accounts" "$TEST_TMP" "$STUBS"

sed "s#/tmp/claude#$TEST_TMP#g" "$ROOT/bin/statusline.sh" > "$SANDBOX/statusline.sh"
chmod +x "$SANDBOX/statusline.sh"

VIOLATIONS="$SANDBOX/violations"
for command_name in curl claude python3; do
    printf '#!/bin/sh\nprintf "%%s\\n" "$0 $*" >> "$SHARED_TEST_VIOLATIONS"\nexit 97\n' > "$STUBS/$command_name"
    chmod +x "$STUBS/$command_name"
done
printf '#!/bin/sh\nprintf "scanner\\n" >> "$SHARED_TEST_VIOLATIONS"\nexit 97\n' > "$STUBS/scanner.py"
chmod +x "$STUBS/scanner.py"

cat > "$SANDBOX/input.json" <<JSON
{
  "model": {"display_name": "Claude Test"},
  "cost": {"total_cost_usd": 1.25, "total_duration_ms": 42000},
  "context_window": {
    "used_percentage": 37.5,
    "total_input_tokens": 12000,
    "total_output_tokens": 3000,
    "current_usage": {"cache_read_input_tokens": 500, "cache_creation_input_tokens": 100},
    "context_window_size": 200000
  },
  "workspace": {"current_dir": "$SANDBOX/project/nested"},
  "session_id": "session-test",
  "effort": {"level": "high"}
}
JSON
mkdir -p "$SANDBOX/project"
git -C "$SANDBOX/project" init -q
printf 'tracked\n' > "$SANDBOX/project/tracked.txt"
git -C "$SANDBOX/project" add tracked.txt
env GIT_AUTHOR_NAME=Test GIT_AUTHOR_EMAIL=test@example.invalid \
    GIT_COMMITTER_NAME=Test GIT_COMMITTER_EMAIL=test@example.invalid \
git -C "$SANDBOX/project" commit -qm initial
git -C "$SANDBOX/project" branch -M main
git -C "$SANDBOX/project" worktree add -q -b feature/agent-metrics-worktree-identity "$WORKTREE"
mkdir -p "$SANDBOX/project/nested"
mkdir -p "$WORKTREE/nested"
project_dir=$(printf '%s' "$SANDBOX/project/nested" | tr '/' '-')
mkdir -p "$TEST_HOME/.claude/projects/$project_dir"
cat > "$TEST_HOME/.claude/projects/$project_dir/session-test.jsonl" <<JSON
{"type":"assistant","message":{"content":[{"type":"tool_use","name":"Bash","input":{"command":"git -C $WORKTREE/nested status"}}]}}
JSON
# Every render reads its clock from STATUSLINE_NOW, so an age the fixtures below set holds however slow the run.
# It runs two days behind the wall clock, a different local date even across a 25-hour day, so a render
# that reads the wall clock instead fails at any speed.
NOW=$(( $(date +%s) - 2 * 86400 ))
export STATUSLINE_NOW="$NOW"
sqlite3 "$TEST_HOME/metrics.sqlite3" >/dev/null <<SQL
pragma journal_mode=wal;
create table minute_metrics(provider text, minute integer, input_tokens integer, output_tokens integer);
insert into minute_metrics values('claude', strftime('%s',$NOW,'unixepoch','localtime','start of day','utc') * 1000, 1200, 34);
SQL
sqlite3 "$TEST_HOME/metrics.sqlite3" "pragma wal_checkpoint(truncate);" >/dev/null
rm -f "$TEST_HOME/metrics.sqlite3-wal" "$TEST_HOME/metrics.sqlite3-shm"
branch=$(git -C "$WORKTREE" branch --show-current)
worktree_root=$(git -C "$WORKTREE" rev-parse --show-toplevel)
pr_cache_key=$(printf '%s\0%s' "$worktree_root" "$branch" | cksum)
pr_cache_key="${pr_cache_key%% *}"
printf '{"state":"OPEN","number":9,"title":"Cached local PR"}\n' > "$TEST_TMP/statusline-pr-${pr_cache_key}.json"

cat > "$TEST_HOME/.accounts/statusline-snapshot.json" <<JSON
{
  "version": 1,
  "generated_at": ${NOW}.5,
  "health": {"last_success_at": ${NOW}.5, "error": null},
  "mode": {"mode": "auto", "label": null, "global_generation": 7},
  "accounts": {
    "work": {
      "five_hour": {"used_pct": 42.5, "resets_at": "$(jq -nr --argjson t $(( NOW - 3600 )) '$t | todate')", "observed_at": $NOW, "stale": false, "pending_reset": false},
      "seven_day": {"used_pct": 66, "resets_at": "2099-01-07T12:00:00Z", "observed_at": $NOW, "stale": false, "pending_reset": false},
      "scoped": [{"kind": "fable", "label": "Fable", "used_pct": 17, "resets_at": "2099-01-07T12:00:00Z", "observed_at": $NOW, "stale": false, "pending_reset": false}],
      "expired": false,
      "live_leases": 2
    },
    "general": {
      "five_hour": {"used_pct": 12, "resets_at": "2099-01-01T12:00:00Z", "observed_at": $NOW, "stale": false, "pending_reset": false},
      "seven_day": {"used_pct": 24, "resets_at": "2099-01-07T12:00:00Z", "observed_at": $NOW, "stale": false, "pending_reset": false},
      "scoped": [],
      "expired": false,
      "live_leases": 0
    },
    "personal": {
      "five_hour": {"used_pct": 91, "resets_at": null, "observed_at": $NOW, "stale": true, "pending_reset": true},
      "seven_day": {"used_pct": null, "resets_at": null, "observed_at": null, "stale": true, "pending_reset": false},
      "scoped": [],
      "expired": true,
      "live_leases": 0
    },
    "ultra": {
      "five_hour": {"used_pct": null, "resets_at": null, "observed_at": $NOW, "stale": false, "pending_reset": false},
      "seven_day": {"used_pct": 5, "resets_at": "2099-01-07T12:00:00Z", "observed_at": $NOW, "stale": false, "pending_reset": false},
      "scoped": [{"kind": "fable", "label": "Fable", "used_pct": 8, "resets_at": "2099-01-07T12:00:00Z", "observed_at": $NOW, "stale": false, "pending_reset": false}],
      "expired": false,
      "live_leases": 0
    },
    "lapsed": {
      "five_hour": {"used_pct": 4, "resets_at": null, "observed_at": 1, "stale": true, "pending_reset": false},
      "seven_day": {"used_pct": 98, "resets_at": null, "observed_at": 1, "stale": true, "pending_reset": false},
      "scoped": [],
      "expired": false,
      "canceled": true,
      "live_leases": 0
    }
  }
}
JSON

cat > "$TEST_HOME/.claude/statusline.conf" <<EOF
SHARED_ACCOUNT_SNAPSHOT=1
SHARED_ACCOUNT_SNAPSHOT_FILE="$TEST_HOME/.accounts/statusline-snapshot.json"
SHARED_ACCOUNT_SNAPSHOT_MAX_AGE=180
AGENT_METRICS_RECORDER=1
AGENT_METRICS_DB="$TEST_HOME/metrics.sqlite3"
SHOW_ACCOUNT_RESETS=1
MAX_COLS="\${MAX_COLS:-}"
SCAN_SCRIPT="$STUBS/scanner.py"
EOF

run_statusline() {
    HOME="$TEST_HOME" PATH="$STUBS:$PATH" SHARED_TEST_VIOLATIONS="$VIOLATIONS" \
        ACCOUNTS_ROUTED_LABEL="${1:-work}" ACCOUNTS_POLICY_SCOPE="${2:-global}" \
        "$SANDBOX/statusline.sh" < "$SANDBOX/input.json"
}

snapshot_home_files() {
    find "$TEST_HOME/.claude" "$TEST_HOME/.accounts" -type f -print0 |
        while IFS= read -r -d '' item_file; do
            stat -c '%n:%i:%Y:%s' "$item_file" 2>/dev/null ||
                stat -f '%N:%i:%m:%z' "$item_file"
        done | sort
}

output=$(run_statusline work)
for expected in "Claude Test" "work" "42.5%" "66%" "17%" "fable" "Personal" "pending" "needs reauth" "15.00k" "1.23k" "⌥ metrics-pane" "#9" "Cached local PR"; do
    [[ "$output" == *"$expected"* ]] || { printf 'missing shared value: %s\n' "$expected" >&2; exit 1; }
done
[[ "$output" != *'■'* ]] || { printf 'a local-machine header rendered with LOCAL_MACHINE_NAME unset\n' >&2; exit 1; }
plain_output=$(printf '%s' "$output" | sed $'s/\033\\[[0-9;]*m//g')
lapsed_line=$(printf '%s\n' "$plain_output" | grep 'Lapsed' || true)
[[ "$lapsed_line" == *'plan canceled'* && "$lapsed_line" != *'stale'* ]] || {
    printf 'a canceled plan does not read as canceled:\n%s\n' "$plain_output" >&2
    exit 1
}
[[ "$plain_output" == *$'model   Claude Test · high\n'* ]] || { printf 'model and effort are jammed together\n' >&2; exit 1; }
[[ "$plain_output" == *$'repo    project\ntree    ⌥ metrics-pane\nbranch  feature/agent-metrics-w…\npr      #9 Cached local PR\n'* ]] || {
    printf 'checkout identity is not split into readable rows\n' >&2
    exit 1
}
[[ "$plain_output" != *'project ›'* ]] || { printf 'default renderer collapsed checkout identity\n' >&2; exit 1; }
[[ "$output" == *$'\033]0;metrics-pane'* ]] || { printf 'shared renderer did not refresh terminal title\n' >&2; exit 1; }
session_line=$(grep '^session ' <<< "$plain_output" || true)
[[ -n "$session_line" && "$session_line" != *stale* ]] || { printf 'a fresh snapshot rendered its 5-hour row stale: %s\n' "$session_line" >&2; exit 1; }
clock_text() {  # $1=epoch, as a reset time renders in the renderer's default zone
    local zone="${STATUSLINE_TZ:-${TZ:-America/Los_Angeles}}"
    { TZ="$zone" date -d "@$1" '+%l:%M%p %Z' 2>/dev/null || TZ="$zone" date -r "$1" '+%l:%M%p %Z'; } | sed 's/^ //; s/AM /am /; s/PM /pm /'
}
[[ "$session_line" == *"resets $(clock_text $(( NOW + 4 * 3600 )))" ]] || { printf 'a 5-hour reset that has passed did not roll forward from the render clock: %s\n' "$session_line" >&2; exit 1; }
[[ "$output" != *"2099-01-01"* ]] || { printf 'raw reset timestamp leaked into renderer\n' >&2; exit 1; }
[[ "$output" != *$'cost   '* ]] || { printf 'shared renderer added cost noise\n' >&2; exit 1; }
general_line=""
while IFS= read -r output_line; do
    [[ "$output_line" == *General* ]] && general_line="$output_line"
done <<< "$plain_output"
[[ -n "$general_line" && "$general_line" != *"~ stale"* ]] || { printf 'fresh account without a scoped limit rendered stale\n' >&2; exit 1; }
ultra_line=$(awk '/^[·*] Ultra /{$1 = $1; print}' <<< "$plain_output")
[[ "$ultra_line" == "· Ultra 5% 8% "[0-9]* && "$ultra_line" != *"—"* ]] || { printf 'a polled account with no 5-hour window did not leave its 5h cells blank: %s\n' "$ultra_line" >&2; exit 1; }
ultra_reset_days=$(( ($(jq -n '"2099-01-07T12:00:00Z" | fromdate') - NOW) / 86400 ))
[[ "$ultra_line" == *" ${ultra_reset_days}d" ]] || { printf 'a local row did not count its reset from the render clock: %s\n' "$ultra_line" >&2; exit 1; }
personal_line=$(awk '/^[·*] Personal /{$1 = $1; print}' <<< "$plain_output")
[[ "$personal_line" == "· Personal 91% pending — — —"* ]] || { printf 'an unpolled weekly window lost its dash: %s\n' "$personal_line" >&2; exit 1; }
local_order=$(awk '/^[·*] (General|Personal|Work) /{printf "%s ", $2}' <<< "$plain_output")
[ "$local_order" = "General Personal Work " ] || { printf 'local accounts are not in name order: %s\n' "$local_order" >&2; exit 1; }
REMOTE_ROOT_DIR="$SANDBOX/remote"
mkdir -p "$REMOTE_ROOT_DIR/devbox"
cat > "$REMOTE_ROOT_DIR/devbox/statusline-snapshot.json" <<JSON
{
  "version": 1,
  "generated_at": $NOW,
  "health": {"last_success_at": $NOW, "error": null},
  "accounts": {
    "team-10": {
      "five_hour": {"used_pct": 55, "resets_at": "2099-01-01T12:00:00Z", "stale": false},
      "seven_day": {"used_pct": 40, "resets_at": "2099-01-07T12:00:00Z", "stale": false},
      "scoped": [],
      "expired": false
    },
    "team-2": {
      "five_hour": {"used_pct": 30, "resets_at": "2099-01-01T12:00:00Z", "stale": false},
      "seven_day": {"used_pct": 35, "resets_at": "2099-01-07T12:00:00Z", "stale": false},
      "scoped": [],
      "expired": false
    },
    "ultra": {
      "five_hour": {"used_pct": null, "resets_at": null, "stale": false},
      "seven_day": {"used_pct": 9, "resets_at": "2099-01-07T12:00:00Z", "stale": false},
      "scoped": [],
      "expired": false
    },
    "team-1": {
      "five_hour": {"used_pct": 8, "resets_at": "2099-01-01T12:00:00Z", "stale": false},
      "seven_day": {"used_pct": 21, "resets_at": "2099-01-07T12:00:00Z", "stale": false},
      "scoped": [{"kind": "fable", "label": "Fable", "used_pct": 3, "resets_at": "2099-01-07T12:00:00Z"}],
      "expired": false
    }
  }
}
JSON
cat > "$REMOTE_ROOT_DIR/devbox/codex-usage.json" <<JSON
{"seat-1": {"fetched_at": $NOW, "rate_limits": {"primary": {"resets_at": $(( NOW + 3 * 86400 + 3600 )), "used_percent": 37, "window_duration_mins": 10080}, "secondary": {"resets_at": $(( NOW + 3600 )), "used_percent": 12, "window_duration_mins": 300}}}}
JSON
write_board_meta() {
    printf '{"name":"devbox","fetched_at":%s,"attempted_at":%s,"error":null,"up":%s,"probe":%s}\n' \
        "$1" "$NOW" "$2" "${3:-null}" > "$REMOTE_ROOT_DIR/devbox/meta.json"
}
render_with_boards() {
    HOME="$TEST_HOME" PATH="$STUBS:$PATH" SHARED_TEST_VIOLATIONS="$VIOLATIONS" \
        ACCOUNTS_ROUTED_LABEL=work ACCOUNTS_POLICY_SCOPE=global \
        REMOTE_BOARDS_DIR="${1:-$REMOTE_ROOT_DIR}" \
        "$SANDBOX/statusline.sh" < "$SANDBOX/input.json" | { if [ -n "${KEEP_COLORS:-}" ]; then cat; else sed $'s/\033\\[[0-9;]*m//g'; fi; }
}

write_board_meta "$NOW" true
board_output=$(render_with_boards)
[[ "$board_output" == *$'\n'"· Team-1 "*"8%"* ]] || { printf 'a fresh board did not render its Claude rows\n' >&2; exit 1; }
session_row=$(grep -n '^ *session ' <<< "$board_output" | cut -d: -f1)
weekly_row=$(grep -n '^ *weekly ' <<< "$board_output" | cut -d: -f1)
[ -n "$session_row" ] && [ "$session_row" -lt "$weekly_row" ] || { printf 'the 5-hour row is not above the weekly row\n' >&2; exit 1; }
board_order=$(awk '/^■ devbox /{on=1; next} on && /^· Team-/{printf "%s ", $2}' <<< "$board_output")
[ "$board_order" = "Team-1 Team-2 Team-10 " ] || { printf 'board accounts are not in natural name order: %s\n' "$board_order" >&2; exit 1; }
remote_ultra_line=$(awk '/^■ devbox /{on=1; next} on && /^· Ultra /{$1 = $1; print}' <<< "$board_output")
[ "$remote_ultra_line" = "· Ultra 9% — —" ] || { printf 'a remote account with no 5-hour window did not leave its 5h cells blank: %s\n' "$remote_ultra_line" >&2; exit 1; }
codex_line=$(awk '/-codex/{$1 = $1; print}' <<< "$board_output")
[ "$codex_line" = "· Seat-1-codex — — 37% — 3d" ] || { printf 'the Codex row is not its label, dashed 5h, week and weekly reset: %s\n' "$codex_line" >&2; exit 1; }

# A remote machine's line carries the board's column names, then its age: bold name, dim rest.
colored_board=$(KEEP_COLORS=1 render_with_boards)
grep -qxF $'\033[1m\033[38;2;220;220;220m■ devbox\033[0m\033[38;2;220;220;220m         5h   reset   week   fable   reset · 0s ago\033[0m' <<< "$(sed 's/^ *//' <<< "$colored_board")" ||
    { printf 'a remote machine line did not carry the column names before its age:\n%s\n' "$colored_board" >&2; exit 1; }
# An unnamed local machine has no line to carry them, so its rows keep a header line of their own.
grep -qE $'^ *\033\\[38;2;220;220;220m  acct +5h +reset +week +fable +reset\033\\[0m$' <<< "$colored_board" ||
    { printf 'an unnamed local board beside remote boards lost its column header:\n%s\n' "$colored_board" >&2; exit 1; }
set_pacing() {  # $1: snapshot file; $2: a jq object for .pacing, or "null" to remove it
    jq --argjson pacing "$2" 'if $pacing == null then del(.pacing) else .pacing = $pacing end' "$1" > "$1.tmp" && mv "$1.tmp" "$1"
}
name_color_of() {  # $1: colored render; $2: row label — the colour code its name is drawn in
    grep -oE "· "$'\033'"\\[[0-9;]*m$2( |"$'\033'")" <<< "$(sed $'s/\033\\[0m//g' <<< "$1")" | head -1 | sed -E 's/^· //; s/'"$2"'.*$//'
}
GREEN=$'\033[38;2;0;175;80m'; RED=$'\033[38;2;255;85;85m'; WHITE=$'\033[38;2;220;220;220m'
# A paced pool shows only as its accounts' name colours: green can take work, red cannot.
set_pacing "$REMOTE_ROOT_DIR/devbox/statusline-snapshot.json" \
    '{"patterns":["team-*"],"budget":15.17,"burned":9,"closed":false,"since":0,"until":0,"problem":null,"takes_work":{"team-1":true,"team-2":false,"seat-1-codex":true}}'
set_pacing "$TEST_HOME/.accounts/statusline-snapshot.json" \
    '{"patterns":["work","personal"],"budget":19.5,"burned":3,"closed":false,"since":0,"until":0,"problem":null,"takes_work":{"work":false,"personal":true}}'
paced_output=$(render_with_boards)
colored_paced=$(KEEP_COLORS=1 render_with_boards)
[ "$(name_color_of "$colored_paced" Team-1)" = "$GREEN" ] && [ "$(name_color_of "$colored_paced" Seat-1-codex)" = "$GREEN" ] ||
    { printf 'a paced account that can take work is not green:\n%s\n' "$colored_paced" >&2; exit 1; }
[ "$(name_color_of "$colored_paced" Team-2)" = "$RED" ] ||
    { printf 'a paced account that cannot take work is not red while its pool-mates stay green:\n%s\n' "$colored_paced" >&2; exit 1; }
[ "$(name_color_of "$colored_paced" Ultra)" = "$WHITE" ] && [ "$(name_color_of "$colored_paced" General)" = "$WHITE" ] ||
    { printf 'an account outside the pool changed its name colour:\n%s\n' "$colored_paced" >&2; exit 1; }
[ "$(name_color_of "$colored_paced" Personal)" = "$WHITE" ] ||
    { printf 'a stale paced row claimed a colour its figures are too old to back:\n%s\n' "$colored_paced" >&2; exit 1; }
[ "$paced_output" = "$board_output" ] ||
    { printf 'a working pace still wrote text on the board:\n%s\n' "$paced_output" >&2; exit 1; }
set_pacing "$REMOTE_ROOT_DIR/devbox/statusline-snapshot.json" \
    '{"patterns":["team-*"],"budget":0,"burned":0,"closed":false,"since":0,"until":0,"problem":"no fresh weekly figure for team-1","takes_work":{}}'
grep -qE "^■ devbox .* · not pacing: no fresh weekly figure for team-1\$" <<< "$(render_with_boards)" ||
    { printf 'a board that cannot pace did not say why at the end of its machine line\n' >&2; exit 1; }
set_pacing "$REMOTE_ROOT_DIR/devbox/statusline-snapshot.json" null
set_pacing "$TEST_HOME/.accounts/statusline-snapshot.json" null

# Boards render in REMOTE_ACCOUNT_BOARDS order, not in directory-name order: "alpha" sorts before "devbox".
mkdir -p "$REMOTE_ROOT_DIR/alpha"
printf '{"version":1,"generated_at":%s,"health":{"last_success_at":%s,"error":null},"accounts":{}}\n' "$NOW" "$NOW" > "$REMOTE_ROOT_DIR/alpha/statusline-snapshot.json"
printf '{"name":"alpha","fetched_at":%s,"attempted_at":%s,"error":null,"up":true,"probe":null}\n' "$NOW" "$NOW" > "$REMOTE_ROOT_DIR/alpha/meta.json"
printf 'REMOTE_ACCOUNT_BOARDS="devbox:devbox alpha:alpha"\n' >> "$TEST_HOME/.claude/statusline.conf"
board_names=$(awk '/^■ (devbox|alpha) /{printf "%s ", $2}' <<< "$(render_with_boards)")
[ "$board_names" = "devbox alpha " ] || { printf 'boards are not in REMOTE_ACCOUNT_BOARDS order: %s\n' "$board_names" >&2; exit 1; }
sed -i.bak '/^REMOTE_ACCOUNT_BOARDS=/d' "$TEST_HOME/.claude/statusline.conf" && rm -f "$TEST_HOME/.claude/statusline.conf.bak"
rm -rf "$REMOTE_ROOT_DIR/alpha"

printf 'ACCOUNTS_HIDE_OTHERS=1\n' >> "$TEST_HOME/.claude/statusline.conf"
only_current=$(render_with_boards)
[[ "$only_current" == *$'\n* Work '* ]] || { printf 'hide-others dropped the routed account row\n' >&2; exit 1; }
[[ "$only_current" != *$'\n· General '* && "$only_current" != *$'\n· Personal '* ]] || { printf 'hide-others kept another local row\n' >&2; exit 1; }
[[ "$only_current" == *$'\n· Team-1 '* ]] || { printf 'hide-others removed a remote board row\n' >&2; exit 1; }
# A board-schedule window in effect replaces hide-others with the rows it names, read in the board's zone.
local_epoch() {  # $1="YYYY-MM-DD HH:MM" $2=zone
    python3 -c 'import sys; from datetime import datetime; from zoneinfo import ZoneInfo; print(int(datetime.fromisoformat(sys.argv[1]).replace(tzinfo=ZoneInfo(sys.argv[2])).timestamp()))' "$1" "$2"
}
shows_every_row() { [[ "$1" == *$'\n· General '* && "$1" == *$'\n· Personal '* ]]; }
schedule_render() {  # $1=local time in $2's zone, $2=board zone
    STATUSLINE_NOW=$(local_epoch "$1" "$2") STATUSLINE_TZ="$2" render_with_boards
}
mkdir -p "$TEST_HOME/.accounts"
# Saturday, Sunday, Tuesday, Friday all day, and Monday, Wednesday, Thursday from 20:00.
printf '%s\n' '{"version":1,"windows":[{"days":[2,5,6,7],"start":0,"end":1440,"show":"all"},{"days":[1,3,4],"start":1200,"end":1440,"show":"all"}]}' \
    > "$TEST_HOME/.accounts/board-schedule.json"
LA=America/Los_Angeles
! shows_every_row "$(schedule_render '2026-11-09 19:59' "$LA")" || { printf 'a schedule showed every row before its window opened\n' >&2; exit 1; }
shows_every_row "$(schedule_render '2026-11-09 20:00' "$LA")" || { printf 'a schedule did not show every row once its window opened\n' >&2; exit 1; }
shows_every_row "$(schedule_render '2026-11-10 23:59' "$LA")" || { printf 'an all-day window closed before midnight\n' >&2; exit 1; }
! shows_every_row "$(schedule_render '2026-11-11 00:00' "$LA")" || { printf 'an all-day window stayed open past midnight\n' >&2; exit 1; }
shows_every_row "$(schedule_render '2026-11-13 09:00' "$LA")" || { printf 'a Friday all-day window did not show every row\n' >&2; exit 1; }
! shows_every_row "$(schedule_render '2026-11-11 01:00' America/New_York)" || { printf 'a schedule took the day from another zone\n' >&2; exit 1; }
shows_every_row "$(schedule_render '2026-11-09 22:30' America/New_York)" || { printf 'a schedule did not follow the board zone\n' >&2; exit 1; }
# A window that names accounts shows only those, beside this session's account.
printf '%s\n' '{"version":1,"windows":[{"days":[3],"start":540,"end":1020,"show":["general"]}]}' \
    > "$TEST_HOME/.accounts/board-schedule.json"
named_only=$(schedule_render '2026-11-11 10:00' "$LA")
[[ "$named_only" == *$'\n· General '* && "$named_only" == *$'\n* Work '* && "$named_only" != *$'\n· Personal '* ]] ||
    { printf 'a window naming accounts did not show exactly those beside the session account\n' >&2; exit 1; }
[[ "$(schedule_render '2026-11-11 17:00' "$LA")" != *$'\n· General '* ]] || { printf 'a window stayed open at its end time\n' >&2; exit 1; }
rm -f "$TEST_HOME/.accounts/board-schedule.json"
sed -i.bak '/^ACCOUNTS_HIDE_OTHERS=1$/d' "$TEST_HOME/.claude/statusline.conf" && rm -f "$TEST_HOME/.claude/statusline.conf.bak"
[[ "$board_output" != *$'\u25b8'* ]] || { printf 'a board without a jobs file rendered a job line\n' >&2; exit 1; }
PANE_TEST_ID=$({ printf 'iterm:PANE-TEST' | shasum -a 256 2>/dev/null || printf 'iterm:PANE-TEST' | sha256sum; } | cut -c1-12)
cat > "$REMOTE_ROOT_DIR/devbox/jobs.json" <<JSON
{
  "version": 1,
  "generated_at": $NOW,
  "jobs": {
    "demo-job": {
      "state": "running", "branch": "andrew/demo", "head": "abc1234",
      "account": "team-2", "origin_session": "session-test", "sent_at": $(( NOW - 3600 )),
      "updated_at": $NOW, "handoffs": 5, "handoffs_last_hour": 3, "report": false,
      "workflows": [
        {"name": "review loop", "started_at": $(( NOW - 720 )),
         "agents_started": 15, "agents_done": 14, "agents_failed": 0, "running": true},
        {"name": "scoping panel", "started_at": $(( NOW - 7200 )),
         "agents_started": 3, "agents_done": 3, "agents_failed": 0, "running": false}
      ]
    },
    "just-done": {
      "state": "done", "branch": "andrew/done", "head": "def5678",
      "account": "team-2", "origin_session": "", "sent_at": $(( NOW - 7200 )),
      "updated_at": $(( NOW - 120 )), "handoffs": 0, "report": true, "workflows": [],
      "messages": [{"id": "m1", "ts": $NOW, "text": "delivered already"}, {"id": "m2", "ts": $NOW, "text": "not yet"}],
      "pr": {"number": 7, "state": "OPEN", "url": "u", "verdict": "☀️", "checked_at": $NOW}
    },
    "unready-pr": {
      "state": "done", "branch": "andrew/unready", "head": "def5679", "unpushed": 2,
      "account": "team-2", "origin_session": "", "sent_at": $(( NOW - 7200 )),
      "updated_at": $(( NOW - 120 )), "handoffs": 0, "report": true, "workflows": [],
      "pr": {"number": 8, "state": "OPEN", "url": "u", "verdict": "", "verdict_stale": true, "conflicts": true, "checked_at": $NOW}
    },
    "their-job": {
      "state": "running", "branch": "andrew/theirs", "head": "1234abc",
      "account": "team-1", "origin_session": "another-session", "sent_at": $(( NOW - 600 )),
      "updated_at": $NOW, "handoffs": 0, "report": false, "workflows": []
    },
    "their-lane-just-landed": {
      "state": "done", "branch": "andrew/landed", "head": "2345bcd",
      "account": "team-1", "origin_session": "another-session", "sent_at": $(( NOW - 600 )),
      "updated_at": $(( NOW - 60 )), "handoffs": 0, "report": true, "workflows": []
    },
    "pane-job": {
      "state": "running", "branch": "andrew/pane", "head": "5678def",
      "account": "team-1", "origin_session": "a-session-this-pane-ran-earlier", "origin_pane": "$PANE_TEST_ID",
      "sent_at": $(( NOW - 600 )), "updated_at": $NOW, "handoffs": 0, "report": false, "workflows": []
    },
    "held-job-on-a-devbox": {
      "state": "held", "held_until": $(( NOW + 3600 )), "branch": "andrew/held", "head": "0fedcba",
      "account": "team-1", "origin_session": "", "sent_at": $(( NOW - 90000 )),
      "updated_at": $(( NOW - 7200 )), "handoffs": 0, "report": false, "workflows": []
    },
    "queued-job": {
      "state": "queued", "queue_position": 3, "branch": "andrew/queued", "head": "0fedcbb",
      "account": "", "origin_session": "", "sent_at": $(( NOW - 90000 )),
      "updated_at": $(( NOW - 7200 )), "handoffs": 0, "report": false, "workflows": []
    },
    "waiting-job": {
      "state": "waiting", "after": "iri-8386", "branch": "andrew/waiting", "head": "0fedcbc",
      "account": "", "origin_session": "", "sent_at": $(( NOW - 90000 )),
      "updated_at": $(( NOW - 7200 )), "handoffs": 0, "report": false, "workflows": []
    },
    "quota-job": {
      "state": "waiting", "branch": "andrew/quota", "head": "0fedcbe",
      "quota": {"since": $(( NOW - 600 )), "next_poll": $(( NOW + 60 )), "walled": ["claude", "codex"], "resumes_at": $NOW},
      "account": "", "origin_session": "", "sent_at": $(( NOW - 90000 )),
      "updated_at": $(( NOW - 7200 )), "handoffs": 0, "report": false, "workflows": []
    },
    "quota-job-later": {
      "state": "waiting", "branch": "andrew/quota-3", "head": "0fedcc0",
      "quota": {"since": $(( NOW - 600 )), "next_poll": $(( NOW + 60 )), "walled": ["claude"], "resumes_at": $(( NOW + 3 * 86400 ))},
      "account": "", "origin_session": "", "sent_at": $(( NOW - 90000 )),
      "updated_at": $(( NOW - 7200 )), "handoffs": 0, "report": false, "workflows": []
    },
    "resume-job": {
      "state": "waiting", "branch": "andrew/resume", "head": "0fedcc1",
      "quota": {"since": $(( NOW - 30 )), "next_poll": $(( NOW + 30 )), "walled": [], "resumes_at": 0},
      "account": "", "origin_session": "", "sent_at": $(( NOW - 90000 )),
      "updated_at": $(( NOW - 7200 )), "handoffs": 0, "report": false, "workflows": []
    },
    "quota-job-no-reset": {
      "state": "waiting", "branch": "andrew/quota-2", "head": "0fedcbf",
      "quota": {"since": $(( NOW - 600 )), "next_poll": $(( NOW + 60 )), "walled": ["claude"], "resumes_at": 0},
      "account": "", "origin_session": "", "sent_at": $(( NOW - 90000 )),
      "updated_at": $(( NOW - 7200 )), "handoffs": 0, "report": false, "workflows": []
    },
    "prompt-job": {
      "state": "prompt", "branch": "andrew/prompt", "head": "0fedcbd",
      "account": "", "origin_session": "", "sent_at": $(( NOW - 90000 )),
      "updated_at": $(( NOW - 7200 )), "handoffs": 0, "report": false,
      "workflows": [{"name": "stuck panel", "started_at": $(( NOW - 600 )),
                     "agents_started": 2, "agents_done": 1, "agents_failed": 0, "running": true}]
    },
    "stale-job": {
      "state": "running", "stale_since": $(( NOW - 180 )), "reads_failed": ["tmux"], "branch": "andrew/stale", "head": "0fedcc2",
      "account": "team-1", "origin_session": "another-session", "sent_at": $(( NOW - 90000 )),
      "updated_at": $(( NOW - 7200 )), "handoffs": 0, "report": false,
      "workflows": [{"name": "carried panel", "started_at": $(( NOW - 600 )),
                     "agents_started": 3, "agents_done": 1, "agents_failed": 0, "running": true}]
    },
    "unknown-job": {
      "state": "unknown", "stale_since": $(( NOW - 60 )), "reads_failed": ["tmux"], "branch": "andrew/unknown", "head": "0fedcc3",
      "account": "", "origin_session": "another-session", "sent_at": $(( NOW - 90000 )),
      "updated_at": $(( NOW - 7200 )), "handoffs": 0, "report": false, "workflows": []
    },
    "starting-job": {
      "state": "starting", "branch": "andrew/starting", "head": "",
      "account": "", "origin_session": "", "sent_at": $(( NOW - 30 )),
      "updated_at": $(( NOW - 7200 )), "handoffs": 0, "report": false, "workflows": []
    },
    "old-job": {
      "state": "done", "branch": "andrew/old", "head": "9abcdef",
      "account": "team-2", "origin_session": "", "sent_at": $(( NOW - 90000 )),
      "updated_at": $(( NOW - 7200 )), "handoffs": 0, "report": true, "workflows": []
    }
  }
}
JSON
mkdir -p "$TEST_HOME/.local/state/photon-jobs/read" && : > "$TEST_HOME/.local/state/photon-jobs/read/m1"
jobs_output=$(render_with_boards)
[[ "$jobs_output" =~ just-done\ +done\ ·\ 2m\ ago\ ·\ \#7\ ☀️ ]] || { printf "a lane's PR and its verdict did not render on its row\n" >&2; exit 1; }
[[ "$jobs_output" =~ just-done\ +done\ .*·\ 1\ unread ]] || { printf 'a lane message this machine has not delivered was not counted on its row\n' >&2; exit 1; }
[[ "$jobs_output" == *"demo-job"*"running"*"team-2"* ]] || { printf 'a running job did not name the account it is on\n' >&2; exit 1; }
[[ "$jobs_output" != *"their-job"* ]] || { printf "another session's job rendered here\n" >&2; exit 1; }
[[ "$jobs_output" != *"this session"* ]] || { printf 'a session showing only its own jobs still marked one as its own\n' >&2; exit 1; }
[[ "$jobs_output" != *"pane-job"* ]] || { printf "another pane's job rendered here\n" >&2; exit 1; }
pane_jobs_output=$(TMUX="" ITERM_SESSION_ID="w0t0p0:PANE-TEST" render_with_boards)
[[ "$pane_jobs_output" == *"pane-job"* ]] || { printf 'a job sent from this pane by an earlier session did not render\n' >&2; exit 1; }
# 22 characters, wider than the held job: a lane that finished recently sizes the column too.
all_jobs_output=$(REMOTE_JOBS_SHOW_ALL=1 REMOTE_JOB_NAME_MAX=22 render_with_boards)
[[ "$all_jobs_output" =~ demo-job\ {15}running ]] || { printf 'a lane that finished recently did not widen the job column\n' >&2; exit 1; }
[[ "$all_jobs_output" == *"their-job"* ]] || { printf 'REMOTE_JOBS_SHOW_ALL=1 did not render every job\n' >&2; exit 1; }
[[ "$(printf '%s\n' "$all_jobs_output" | grep -c 'this session')" = "1" && "$all_jobs_output" == *"demo-job"*"this session"* ]] || { printf 'with every job on screen, only the one this session sent is marked\n' >&2; exit 1; }
{ [[ "$jobs_output" == *"demo-job"*"team-2 · 3 handoffs in 1h"* ]] && [[ "$jobs_output" != *"5 handoffs"* ]]; } \
    || { printf "a running job's row did not count only the last hour's moves the router made\n" >&2; exit 1; }
[[ "$jobs_output" =~ unready-pr\ +done\ ·\ 2m\ ago\ ·\ \#8\ ·\ verdict\ stale\ ·\ conflicts\ ·\ 2\ unpushed ]] \
    || { printf 'a PR with a verdict on an older head, a conflict and unpushed work did not say so on its row\n' >&2; exit 1; }
[[ "$jobs_output" == *"review loop"*"14/15 agents"* ]] || { printf "a running job's running workflow did not render\n" >&2; exit 1; }
[[ "$jobs_output" != *"scoping panel"* ]] || { printf 'a workflow that is not running still rendered\n' >&2; exit 1; }
[[ "$jobs_output" == *"just-done"*"done"*"2m ago"* ]] || { printf 'a job that finished recently did not render its state and age\n' >&2; exit 1; }
[[ "$jobs_output" != *"old-job"* ]] || { printf 'a job that finished long ago still rendered\n' >&2; exit 1; }
[[ "$jobs_output" =~ held-job-on-a-devbox\ +held\ ·\ resumes\ [0-9]{1,2}:[0-9]{2}[ap]m\ [A-Z]+ ]] || { printf 'a held job did not say when it resumes\n' >&2; exit 1; }
[[ "$jobs_output" =~ queued-job\ +queued\ ·\ \#3\ in\ line ]] || { printf 'a queued job did not say its place in line\n' >&2; exit 1; }
[[ "$jobs_output" =~ waiting-job\ +waiting\ ·\ after\ iri-8386 ]] || { printf 'a stacked lane did not say which lane it waits on\n' >&2; exit 1; }
# A resume later than today names its date; one today, the time alone.
{ [[ "$jobs_output" =~ quota-job\ +waiting\ ·\ quota\ ·\ resumes\ ~[0-9]{1,2}:[0-9]{2}[ap]m\ [A-Z]+ ]] \
    && [[ "$jobs_output" =~ quota-job-later\ +waiting\ ·\ quota\ ·\ resumes\ ~[A-Z][a-z]{2}\ [0-9]{1,2}\ [0-9]{1,2}:[0-9]{2}[ap]m\ [A-Z]+ ]] \
    && printf '%s\n' "$jobs_output" | grep -qE 'quota-job-no-reset +waiting · quota$'; } \
    || { printf 'a lane paused at the quota wall did not say so, and when it resumes where the board knows\n' >&2; exit 1; }
printf '%s\n' "$jobs_output" | grep -qE 'resume-job +waiting · between runs$' || { printf 'a lane whose launcher is between runs short of a wall did not say so\n' >&2; exit 1; }
# Another session's lanes, so only the render of every session's lanes draws them.
printf '%s\n' "$all_jobs_output" | grep -qE 'stale-job +running · team-1 · reads failing 3m$' \
    || { printf 'a lane whose box reads are failing did not say so, and since when\n' >&2; exit 1; }
colored_jobs_output=$(KEEP_COLORS=1 REMOTE_JOBS_SHOW_ALL=1 render_with_boards)
[[ "$(printf '%s\n' "$colored_jobs_output" | grep stale-job)" == *$'\033[38;2;220;220;220mrunning'* ]] \
    || { printf 'the last known state of a lane the box could not read rendered as a live one\n' >&2; exit 1; }
[[ "$(printf '%s\n' "$colored_jobs_output" | grep 'carried panel')" == *$'\033[38;2;220;220;220m1/3'* ]] \
    || { printf 'a workflow carried from the last read rendered as a live one\n' >&2; exit 1; }
[[ "$all_jobs_output" =~ unknown-job\ +unknown ]] || { printf 'a lane whose state the box has never read aged off the status line\n' >&2; exit 1; }
[[ "$jobs_output" =~ starting-job\ +starting ]] || { printf 'a lane that is starting aged off the status line like a finished one\n' >&2; exit 1; }
[[ "$jobs_output" =~ prompt-job\ +prompt ]] ||{ printf 'a lane stopped at a dialog, which writes nothing, aged off the status line\n' >&2; exit 1; }
[[ "$jobs_output" == *"stuck panel"*"1/2 agents"* ]] || { printf "a lane at a prompt hid its running workflow\n" >&2; exit 1; }
[[ "$(printf '%s\n' "$colored_jobs_output" | grep prompt-job)" == *$'\033[38;2;255;85;85mprompt'* ]] || { printf 'a lane stopped at a dialog did not render its state in red\n' >&2; exit 1; }
# 20 characters, the widest name on either board: a held job sizes the column like a running one.
[[ "$jobs_output" =~ demo-job\ {13}running ]] || { printf "a held job's name did not widen the job column\n" >&2; exit 1; }
prompt_root="$SANDBOX/remote-prompt"
cp -R "$REMOTE_ROOT_DIR" "$prompt_root"
jq '.jobs |= (del(."held-job-on-a-devbox") | with_entries(if .key == "prompt-job" then .key = "prompt-job-on-devbox" else . end))' \
    "$REMOTE_ROOT_DIR/devbox/jobs.json" > "$prompt_root/devbox/jobs.json"
[[ "$(render_with_boards "$prompt_root")" =~ demo-job\ {13}running ]] || { printf "a prompt job's name did not widen the job column\n" >&2; exit 1; }
board_table_line=$(printf '%s\n' "$board_output" | grep -n 'Work' | head -1 | cut -d: -f1)
board_header_line=$(printf '%s\n' "$board_output" | grep -n '■ devbox ' | head -1 | cut -d: -f1)
[ "$board_header_line" -gt "$board_table_line" ] || { printf 'the board block did not render under the local table\n' >&2; exit 1; }

printf 'LOCAL_MACHINE_NAME="laptop"\n' >> "$TEST_HOME/.claude/statusline.conf"
named_output=$(render_with_boards)
[[ "$named_output" == *'■ laptop'* ]] || { printf 'LOCAL_MACHINE_NAME did not render a header\n' >&2; exit 1; }
local_header_line=$(printf '%s\n' "$named_output" | grep -n '■ laptop' | head -1 | cut -d: -f1)
named_table_line=$(printf '%s\n' "$named_output" | grep -n 'Work' | head -1 | cut -d: -f1)
named_board_header_line=$(printf '%s\n' "$named_output" | grep -n '■ devbox ' | head -1 | cut -d: -f1)
[ "$local_header_line" -lt "$named_table_line" ] || { printf 'the local-machine header did not render above the local table\n' >&2; exit 1; }
[ "$named_table_line" -lt "$named_board_header_line" ] || { printf 'the remote board no longer renders under the local table once named\n' >&2; exit 1; }
grep -qE '^ *■ laptop +5h +reset +week +fable +reset$' <<< "$named_output" ||
    { printf 'the local machine line did not carry the column names:\n%s\n' "$named_output" >&2; exit 1; }
[[ "$named_output" != *"acct"* ]] || { printf 'a named local machine still drew a column header line:\n%s\n' "$named_output" >&2; exit 1; }
sed -i.bak '/^LOCAL_MACHINE_NAME=/d' "$TEST_HOME/.claude/statusline.conf" && rm -f "$TEST_HOME/.claude/statusline.conf.bak"

right_edge() {  # $1: a line; $2: text in it — the column its last character sits in
    # The markers are one column wide but more than one byte, which a C locale would count.
    local line="${1/■/#}" before
    line="${line/·/#}"
    before="${line%%"$2"*}"
    printf '%s' "$(( ${#before} + ${#2} ))"
}
# A machine name longer than every account name widens the name column for every line.
printf 'LOCAL_MACHINE_NAME="workstation-under-desk"\n' >> "$TEST_HOME/.claude/statusline.conf"
long_local_output=$(render_with_boards)
long_local_line=$(grep '■ workstation-under-desk ' <<< "$long_local_output")
long_general_row=$(grep '· General ' <<< "$long_local_output")
[ "$(right_edge "$long_local_line" week)" -eq "$(right_edge "$long_general_row" 24%)" ] ||
    { printf 'a long local machine name pushed its column names off the rows beneath:\n%s\n' "$long_local_output" >&2; exit 1; }
sed -i.bak '/^LOCAL_MACHINE_NAME=/d' "$TEST_HOME/.claude/statusline.conf" && rm -f "$TEST_HOME/.claude/statusline.conf.bak"
long_root="$SANDBOX/remote-long"
mkdir -p "$long_root"
cp -R "$REMOTE_ROOT_DIR/devbox" "$long_root/workstation-under-desk"
rm -f "$long_root/workstation-under-desk/jobs.json"
long_remote_output=$(render_with_boards "$long_root")
long_remote_line=$(grep '■ workstation-under-desk ' <<< "$long_remote_output")
long_team_row=$(grep '· Team-2 ' <<< "$long_remote_output")
[ "$(right_edge "$long_remote_line" week)" -eq "$(right_edge "$long_team_row" 35%)" ] ||
    { printf 'a long remote machine name pushed its column names off the rows beneath:\n%s\n' "$long_remote_output" >&2; exit 1; }

write_board_meta "$(( NOW - 3600 ))" true
set_pacing "$REMOTE_ROOT_DIR/devbox/statusline-snapshot.json" \
    '{"patterns":["team-*"],"budget":15.17,"burned":9,"closed":false,"since":0,"until":0,"problem":null,"takes_work":{"team-1":true}}'
stale_board_output=$(render_with_boards)
[[ "$stale_board_output" == *"reset · 1h ago"* ]] || { printf 'a stale board did not render its age\n' >&2; exit 1; }
[[ "$stale_board_output" == *"· Team-1 "*"8%"* ]] || { printf 'a stale board zeroed its last numbers\n' >&2; exit 1; }
[ "$(name_color_of "$(KEEP_COLORS=1 render_with_boards)" Team-1)" = "$WHITE" ] ||
    { printf 'a board too old to trust still coloured a paced name\n' >&2; exit 1; }
set_pacing "$REMOTE_ROOT_DIR/devbox/statusline-snapshot.json" null

write_board_meta 0 true
no_data_output=$(render_with_boards)
grep -qE '^ *■ devbox · no data$' <<< "$no_data_output" || { printf 'a board with no data changed its line:\n%s\n' "$no_data_output" >&2; exit 1; }

write_board_meta "$NOW" false
stopped_board_output=$(render_with_boards)
grep -qE '^ *■ devbox · stopped$' <<< "$stopped_board_output" || { printf 'a stopped board changed its line:\n%s\n' "$stopped_board_output" >&2; exit 1; }
[[ "$stopped_board_output" != *"· Team-1 "* ]] || { printf 'a stopped board still rendered rows\n' >&2; exit 1; }
[[ "$stopped_board_output" != *"demo-job"* ]] || { printf 'a stopped board still rendered its jobs\n' >&2; exit 1; }

write_board_meta "$NOW" null '"auth"'
auth_board_output=$(render_with_boards)
[[ "$auth_board_output" == *"reset · login expired"* ]] || { printf 'a board whose up-check login expired did not say so\n' >&2; exit 1; }
rm -f "$REMOTE_ROOT_DIR/devbox/jobs.json"

mkdir -p "$SANDBOX/empty-remote"
no_board_output=$(render_with_boards "$SANDBOX/empty-remote")
plain_baseline=$(run_statusline work | sed $'s/\033\\[[0-9;]*m//g')
[ "$no_board_output" = "$plain_baseline" ] || { printf 'no configured board changed the render\n' >&2; exit 1; }

wide_output=$(MAX_COLS=100 COLUMNS=80 run_statusline work)
wide_plain=$(printf '%s' "$wide_output" | sed $'s/\033\\[[0-9;]*m//g')
wide_first_line="${wide_plain%%$'\n'*}"
[[ "${#wide_first_line}" -eq 97 ]] || { printf 'shared renderer did not claim the usable panel width\n' >&2; exit 1; }
wide_prefix="${wide_first_line%%model*}"
[[ -n "$wide_prefix" ]] || { printf 'shared renderer left the status block against the margin\n' >&2; exit 1; }
[[ "$wide_plain" == *$'\n'"${wide_prefix}time"* ]] || { printf 'shared renderer did not center rows as one block\n' >&2; exit 1; }
narrow_output=$(MAX_COLS=20 run_statusline work)
narrow_plain=$(printf '%s' "$narrow_output" | sed $'s/\033\\[[0-9;]*m//g')
narrow_first_line="${narrow_plain%%$'\n'*}"
[[ "$narrow_first_line" == "model   Claude Test · high" ]] || { printf 'narrow shared renderer padded the first row\n' >&2; exit 1; }
compact_output=$(STATUSLINE_FORMAT=sigil run_statusline work)
[[ "$compact_output" == *"project › ⌥ metrics-pane"*"#9"* ]] || {
    printf 'compact renderer hid worktree or PR identity\n' >&2
    exit 1
}
pane_output=$(run_statusline work pane)
[[ "$pane_output" == *"pane pinned"* ]] || { printf 'pane policy scope not shown\n' >&2; exit 1; }
router_state="$TEST_TMP/account-router-parent-$$/state.json"
rm -rf "$(dirname "$router_state")"
mkdir -p "$(dirname "$router_state")"
printf 'global\n' > "${router_state%.json}.policy"
sidecar_output=$(ACCOUNTS_ROUTER_STATE="$router_state" run_statusline work pane)
[[ "$sidecar_output" != *"pane pinned"* ]] || { printf 'router policy sidecar did not override the launch-time scope\n' >&2; exit 1; }
rm -rf "$(dirname "$router_state")"
jq '.session_id = "session-test"' "$SANDBOX/input.json" > "$SANDBOX/router-input.json"
mkdir -p "$(dirname "$router_state")"
printf '{"handoffs": 25, "handoff_times": [1000, 2000]}\n' > "$router_state"
HOME="$TEST_HOME" PATH="$STUBS:$PATH" SHARED_TEST_VIOLATIONS="$VIOLATIONS" \
    ACCOUNTS_ROUTED_LABEL=work ACCOUNTS_POLICY_SCOPE=global \
    ACCOUNTS_ROUTER_STATE="$router_state" \
    "$SANDBOX/statusline.sh" < "$SANDBOX/router-input.json" >/dev/null
jq -e '.session_id == "session-test" and .label == "work" and .handoffs == 25 and .handoff_times == [1000, 2000]' "$router_state" >/dev/null \
    || { printf 'a shared render did not keep the router state or the move record the router seeded\n' >&2; exit 1; }
rm -rf "$(dirname "$router_state")"
[ ! -s "$VIOLATIONS" ] || { printf 'forbidden command invoked:\n' >&2; tee /dev/stderr < "$VIOLATIONS"; exit 1; }
[ ! -e "$TEST_TMP/statusline-raw.json" ]
[ ! -e "$TEST_TMP/statusline-usage-cache.json" ]
[ ! -e "$TEST_TMP/statusline-profile-cache.json" ]

before=$(snapshot_home_files)
pids=()
for _ in 1 2 3 4 5 6; do
    run_statusline work > "$SANDBOX/concurrent-${_}.out" &
    pids+=("$!")
done
for pid in "${pids[@]}"; do wait "$pid"; done
after=$(snapshot_home_files)
[ "$before" = "$after" ] || { printf 'shared render wrote under HOME\n' >&2; exit 1; }
[ ! -s "$VIOLATIONS" ]

snapshot_file="$TEST_HOME/.accounts/statusline-snapshot.json"
jq '.health.error = "upstream unavailable" | .accounts.work.five_hour.stale = true' "$snapshot_file" > "$SANDBOX/snapshot.next"
mv "$SANDBOX/snapshot.next" "$snapshot_file"
output=$(run_statusline work)
[[ "$output" == *"42.5%"* ]]
[[ "$output" == *"stale"* ]]
[[ "$output" == *"snapshot error"* ]]
[[ "$output" != *"upstream unavailable"* ]]

output=$(run_statusline absent)
[[ "$output" == *"unknown"* ]]
[[ "$output" == *"stale"* ]]
[[ "$output" != *"session"*" 0%"* ]]

rm "$TEST_HOME/metrics.sqlite3"
printf '{"today":{"total_tokens":9876}}\n' > "$TEST_HOME/.claude/token-scan-summary.json"
output=$(run_statusline work)
[[ "$output" == *"9.88k"* ]] || { printf 'legacy usage fallback was not rendered\n' >&2; exit 1; }

printf '{"version":1,"accounts":{"work":{"five_hour":{},"seven_day":{},"scoped":[]}}}' > "$snapshot_file"
output=$(run_statusline work)
[[ "$output" == *"work"* ]]
[[ "$output" == *"stale"* ]]
[[ "$output" != *"session"*" 0%"* ]]

printf '{not-json' > "$snapshot_file"
output=$(run_statusline work)
[[ "$output" == *"unknown"* ]]
[[ "$output" == *"stale"* ]]

cat > "$TEST_HOME/.claude/statusline.conf" <<EOF
SHOW_ACCOUNT_RESETS=0
MAX_COLS=120
SCAN_SCRIPT="$STUBS/scanner.py"
EOF
unset_output=$(HOME="$TEST_HOME" PATH="$STUBS:$PATH" SHARED_TEST_VIOLATIONS="$VIOLATIONS" \
    "$SANDBOX/statusline.sh" < "$SANDBOX/input.json")
printf '\nSHARED_ACCOUNT_SNAPSHOT=0\n' >> "$TEST_HOME/.claude/statusline.conf"
disabled_output=$(HOME="$TEST_HOME" PATH="$STUBS:$PATH" SHARED_TEST_VIOLATIONS="$VIOLATIONS" \
    "$SANDBOX/statusline.sh" < "$SANDBOX/input.json")
[ "$unset_output" = "$disabled_output" ] || { printf 'disabled mode changed legacy output\n' >&2; exit 1; }

printf 'shared snapshot tests passed\n'
