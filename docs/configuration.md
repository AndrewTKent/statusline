# Configuration

Create `~/.claude/statusline.conf` (bash, sourced directly). Full annotated version with every knob: [`config/statusline.conf.example`](../config/statusline.conf.example). All settings are optional — the script works with no config file at all.

## Cost and format

| Key | Example | Effect |
|-----|---------|--------|
| `DAILY_BUDGET` | `20` | Daily cost ceiling; enables the `budget` row |
| `FORMAT` | `default` | `default \| compact \| narrow \| sigil \| sparkline \| rprompt \| iterm2`; the `STATUSLINE_FORMAT` env var also sets it. See [formats.md](formats.md) |
| `NARROW_THRESHOLD` | `60` | Terminal width below which `default` falls through to `narrow` |
| `STATUSLINE_STABLE_HEIGHT` | `0` | Stop padding a multi-line render to the tallest it has been this session (default on: Claude Code never reclaims the rows a shorter status line leaves behind). The high-water mark per session and format lives in `~/.accounts/statusline-height/`; a mark last raised more than three days ago is pruned |

## Account labels and routing

| Key | Example | Effect |
|-----|---------|--------|
| `ACCOUNT_LABELS` | `"work:*@company.com personal:me@example.com"` | Email pattern → short tag, first match wins |
| `LABEL_COLORS` | `"work:cyan personal:magenta"` | Tag → color for the `account` row (unmapped tags default to orange) |
| `EMAIL_PAYER_MAP` | `"work:you@company.com personal:me@example.com"` | Which plan paid, for the token scanner's `payer` dimension (independent of the work/personal classifier below) |
| `SHOW_ACCOUNT_RESETS` | `1` | Adds a per-account board (5h%, reset, week%, fable%, reset, work-unit cap) below the main rows |
| `ACCOUNTS_EXCLUDE` | `"alumni"` | Labels kept off the board and out of routing |
| `ACCOUNTS_HIDE` | `"personal"` | Labels kept in routing but off the board; this session's account always renders |
| `ACCOUNTS_HIDE_OTHERS` | `1` | This session's account is the only local row on the board; remote boards still render. A window from `accounts schedule` overrides it and `ACCOUNTS_HIDE` while it is open |
| `SHARED_ACCOUNT_SNAPSHOT` | `1` | Read account/routing/quota rows only from the private accounts snapshot; use `accounts watch --interval 60` to refresh it explicitly |
| `SHARED_ACCOUNT_SNAPSHOT_FILE`, `SHARED_ACCOUNT_SNAPSHOT_MAX_AGE` | | Override the snapshot path or stale threshold |
| `ACCOUNTS_HARD_SESSION_LIMIT` | `0` | Opt out of proactive routing at a plan wall (100% five-hour, 100% weekly, or 100% Fable for a Fable session); account pins are bypassed only at those boundaries |
| `ACCOUNTS_STRICT_QUOTA` | `1` | Refuse to launch when no account has quota, and terminate at a hard limit when no replacement is available; by default Claude opens and stays open for session history and reset monitoring |
| `ACCOUNTS_HOLD_FOR_RESET` | `1` | When no account can take the work, stop Claude, wait until a window resets and resume it, instead of keeping the interface open (off by default) |
| `ACCOUNTS_PINS` | `0` | Turn pins off on this machine: `accounts set <label>` and `accounts pane set` refuse, and a stored pin, global or per pane, or an `ACCOUNTS_PIN` set for one launch, is ignored, so every launch and handoff routes by headroom (on by default) |
| `ACCOUNTS_ROUTE_ORDER` | `"acme-max*"` | Label patterns whose accounts take work first, the first group leading; an account no pattern matches goes last, and room per live session decides within a group. Unset, every launch and handoff goes by room per live session alone ([accounts.md](accounts.md#which-accounts-take-work-first)) |
| `ACCOUNTS_PACED` | `"acme-team-*"` | Label patterns whose accounts are each paced to run out close to their own weekly reset: every local day each gets its own share, what it has left spread over the hours to its reset by how much work the machine does in them. An account takes new work first while it is short of its share and has room for the sessions it holds, and none past its share until local midnight; a session running on it stays while its prompt cache is warm and moves to where new work goes once idle past the cache's hour. The board draws a paced account's name green while it can take work and red once it cannot. Unset, nothing is paced ([accounts.md](accounts.md#spending-accounts-evenly-over-their-week)) |
| `ACCOUNTS_PACED_DRAIN_HOURS` | `24` | How long before its weekly reset a paced account is drained: its share is all it has left, it leads the other paced accounts, and it takes work past its share. `0` turns draining off ([accounts.md](accounts.md#spending-accounts-evenly-over-their-week)). |
| `ACCOUNTS_PACED_LEAD_HOURS` | `18` | How long before its weekly reset a paced account is paced to run out, so it ends close to empty rather than with points left ([accounts.md](accounts.md#spending-accounts-evenly-over-their-week)) |
| `ACCOUNTS_PACED_WEEKEND` | `0.05` | The work a weekend hour holds against a weekday daytime hour's 1, for spreading a paced account's week over its days |
| `ACCOUNTS_PACED_NIGHT` | `0.15` | The same for a night hour, one in `ACCOUNTS_PACED_NIGHT_HOURS` |
| `ACCOUNTS_PACED_NIGHT_HOURS` | `2-10` | The night hours, `<from>-<to>` in local o'clock; may wrap midnight, as `22-7` does |
| `ACCOUNTS_LAST` | `"acme-max-3"` | Label patterns whose accounts take a session only when every other Claude account is at its five-hour or weekly wall, signed out or excluded; lanes on them go back by themselves once another account has room. Unset, no account is held back ([accounts.md](accounts.md#an-account-used-only-when-the-others-are-out)) |
| `ACCOUNTS_RUN_TO_WALL` | `"acme-max-1"` | Label patterns whose accounts take work up to 100% of their week instead of stopping at 90%. On a paced account, by its board name (`<label>-codex` for Codex), it burns that account's whole week unpaced; `accounts status` flags it `[paced, runs to its wall]` ([accounts.md](accounts.md#running-an-account-to-its-wall)) |
| `ACCOUNTS_PREFER` | `codex` | Which kind of account `accounts lead` names first: `codex`, `claude` or `auto` (the default, the paced lead, then Claude, then Codex). The other kind is used only when the preferred one has no account that can take the work; pacing still decides which accounts can. Set it with `accounts prefer` ([accounts.md](accounts.md)) |
| `ACCOUNTS_BOX` | `"my-host"` | The ssh host a bare `accounts login --box <label>` logs in (default: the first `ACCOUNTS_SYNC_HOSTS` entry) |

Keys for remote boards, unattended jobs and the handoff notice are described in [accounts.md](accounts.md).

## Token classifier

Feeds the `tokens` row's work/personal split — see `bin/scan-tokens.py` and [token-scanning.md](token-scanning.md).

| Key | Effect |
|-----|--------|
| `WORK_PATHS`, `PERSONAL_PATHS` | Comma-separated cwd/file-path substrings |
| `WORK_KEYWORDS`, `PERSONAL_KEYWORDS` | Comma-separated prompt keywords (weighted 3× a path hit) |

## Bounty and challenge tracker

Opt-in token-goal ETA.

| Key | Effect |
|-----|--------|
| `CHALLENGE_GOAL_M`, `CHALLENGE_LABEL` | Token goal in millions and the label of its row (see the header comment in `bin/statusline.sh`) |
| `CHALLENGE_START`, `BOUNTY_TARGET_TOKENS`, `BOUNTY_LOOKBACK_DAYS`, `BOUNTY_SESSION_GAP_MIN` | Bounty window and target |

## Row visibility

Each defaults on when its data exists; `0` hides it: `SHOW_FABLE_ROW`, `SHOW_TOKENS_ROW`, `SHOW_CHALLENGE_ROW`, `SHOW_BOUNTY_ROW`.

## Live state stack row

`SHOW_BACKENDS_ROW=1` (opt-in) adds a `stack` row from `bin/live-state.py`: a snapshot across Claude (`account-resets.json`), Codex (newest `state_N.sqlite`), and remote autobuild agents (`$AGENT_SESSIONS_PATH`).
