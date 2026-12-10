# Configuration

Create `~/.claude/statusline.conf` (bash, sourced directly). Full annotated version with every knob: [`config/statusline.conf.example`](../config/statusline.conf.example). All settings are optional — the script works with no config file at all.

## Cost and format

| Key | Example | Effect |
|-----|---------|--------|
| `DAILY_BUDGET` | `20` | Daily cost ceiling; enables the `budget` row |
| `FORMAT` | `default` | `default \| compact \| narrow \| sigil \| sparkline \| rprompt \| iterm2`; the `STATUSLINE_FORMAT` env var also sets it. See [formats.md](formats.md) |
| `NARROW_THRESHOLD` | `60` | Terminal width below which `default` falls through to `narrow` |
| `STATUSLINE_STABLE_HEIGHT` | `0` | Stop padding a multi-line render to the tallest it has been this session (default on: Claude Code never reclaims the rows a shorter status line leaves behind). The high-water mark per session and format lives in `~/.accounts/statusline-height/`; a mark last raised more than three days ago is pruned |

## Branch display

| Key | Example | Effect |
|-----|---------|--------|
| `BRANCH_PREFIX_STRIP` | `"you/"` | Strip a literal prefix off the displayed branch name |
| `MAX_BRANCH` | `24` | Max visible branch chars before an ellipsis |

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
| `ACCOUNTS_ROUTE_ORDER` | `"acme-max*"` | Label patterns whose accounts take work first, the first group leading; an account no pattern matches goes last, and headroom decides within a group. Unset, every launch and handoff goes by headroom alone ([accounts.md](accounts.md#which-accounts-take-work-first)) |
| `ACCOUNTS_PACED` | `"acme-team-*"` | Label patterns whose accounts share one budget a local day, their weekly allowance spread evenly to each reset: they take work first while it lasts and none once it is burned, until local midnight. The board draws a paced account's name green while it can take work and red once it cannot. Unset, nothing is paced ([accounts.md](accounts.md#spending-accounts-evenly-over-their-week)) |
| `ACCOUNTS_PACED_DRAIN_HOURS` | `48` | How long before its weekly reset a paced account is drained: it brings all it has left to the day's budget, leads the other paced accounts, and keeps taking work once the budget is burned. `0` turns draining off ([accounts.md](accounts.md#spending-accounts-evenly-over-their-week)). |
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
