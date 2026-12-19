#!/bin/bash
# The default status line has no session time row, and its account row names
# only the account: a stored pin, a launch pin and pins off leave it as is.
set -u

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
repo="$(dirname "$here")"

sandbox="$(mktemp -d)"
trap 'rm -rf "$sandbox"' EXIT
mkdir -p "$sandbox/.claude" "$sandbox/.accounts" "$sandbox/claude" "$sandbox/proj"
printf '{"version": 2, "mode": "set", "label": "b", "global_generation": 1}\n' >"$sandbox/.accounts/mode.json"

script="$sandbox/statusline.sh"
sed "s#/tmp/claude#$sandbox/claude#g" "$repo/bin/statusline.sh" >"$script"
input="$sandbox/input.json"
sed "s#__CWD__#$sandbox/proj#g" "$here/fixtures/input.json" >"$input"

render() {  # $1: statusline.conf contents, $2: ACCOUNTS_PIN
    printf 'MAX_COLS=200\n%s\n' "$1" >"$sandbox/.claude/statusline.conf"
    (cd "$sandbox/proj" && env -u CLAUDE_CONFIG_DIR -u ACCOUNTS_ROUTER_STATE -u ACCOUNTS_ROUTED_ORG_UUID \
        HOME="$sandbox" TZ=UTC ACCOUNTS_ROUTED_LABEL=a ACCOUNTS_ROUTED_EMAIL=a@example.com ACCOUNTS_PIN="$2" \
        bash "$script" <"$input") 2>/dev/null | sed 's/\x1b\[[0-9;]*m//g'
}

fail() { echo "FAIL: $1" >&2; exit 1; }

case "$(render "" "")" in *$'\ntime '*) fail "a session time row rendered" ;; esac

for case_args in "|" "|b" "ACCOUNTS_PINS=0|b"; do
    account_row=$(render "${case_args%%|*}" "${case_args#*|}" | grep '^account ')
    [ "$account_row" = "account a@example.com · a" ] ||
        fail "account row is '$account_row' with conf '${case_args%%|*}' and launch pin '${case_args#*|}'"
done

echo "OK test_account_row_render"
