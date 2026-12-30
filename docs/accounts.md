# Accounts

`accounts` (`bin/accounts.py`) and `codex-accounts` (`bin/codex_accounts.py`)
provide per-session routing and headroom boards. Each Claude account gets a
native config under `~/.accounts/profiles/<label>`; each Codex account gets an
isolated `CODEX_HOME` under `~/.codex-accounts/profiles/<label>`.
Credentials and entitlement caches are isolated; projects, transcripts, settings,
skills, and plugins are shared. Interactive sessions remain first-party
subscription sessions instead of API-token sessions.

For shared statusline rendering, enable `SHARED_ACCOUNT_SNAPSHOT=1` in
`statusline.conf`. The router installer registers a launch agent that runs
`accounts poll` every minute; `accounts watch --interval 60` is the foreground
alternative.

## Install

Install the router from a local checkout:

```bash
./install-account-router.sh
```

The installer puts the Claude router wrapper at `~/.local/bin/claude`, keeps
native Claude binaries under `~/.local/share/claude/versions`, installs both
router toolsets under `~/.local/bin`, and prepends supervised launchers from
`~/.accounts/bin` and `~/.codex-accounts/bin` in new zsh sessions.

A running router looks up the native binary again at every launch, so an install
or a Claude update during a session is safe. A router started directly by another
router replaces itself with that binary.

## Quota limits

Hard-limit routing is on by default. A supervised session resumes on another
safe account on the next supervisor check after its account reaches 100% of
the five-hour or weekly window. When none is available, Claude stays open so
you can read the session and monitor reset times. The router keeps checking
for a replacement account. `ACCOUNTS_STRICT_QUOTA=1` opts into terminating
instead. A Fable session is also moved at 100% Fable utilization, falling back
to Opus on the
same account when its general windows still have headroom. That fallback
happens inside the running process, whether the session launched on Fable or
switched to it later (`ACCOUNTS_FABLE_FALLBACK_MODEL` changes the model), and
the session returns to Fable on its own once the window resets; only a move to
another account restarts it. Claude's quota enforcement and extra-usage settings
still govern model calls; leaving the interface open does not change them.
`ACCOUNTS_HARD_SESSION_LIMIT=0` turns off proactive hard-limit routing.

`ACCOUNTS_HOLD_FOR_RESET=1` changes what happens at a hard limit when no
other account can take the session. With the hold on, the router stops the
child, then sleeps until the soonest reset on the board plus two minutes, polls, and tries to route
again, re-holding if there is still no room. No sleep runs longer than 15
minutes, which is also how often it rechecks a board that names no reset at all:
once a five-hour reset slips into the past on a row the poll has not advanced,
the soonest moment left on the board is the weekly reset, and sleeping to that
would park the session for days. Within a sleep it waits in 30-second slices
against the wall clock, so a suspended machine wakes on time. The stderr line
says when it will resume, in local time. Ctrl-C ends a hold and exits as it does
today. The hold also applies before the first launch, so a session started with
every account walled waits instead of opening on an exhausted one.

A resumed session carries a first message saying it was held, from when to when
and why, whatever `ACCOUNTS_HANDOFF_NOTICE` is set to — a held session that comes
back silently is the failure the hold exists to fix. As with a move, a session
with no transcript to resume gets its original prompt again instead, because
nothing was in flight to report. Each hold counts as one handoff in the move
count the status line shows.

`ACCOUNTS_HARD_SESSION_LIMIT` and `ACCOUNTS_STRICT_QUOTA` are listed in [configuration.md](configuration.md#account-labels-and-routing).

## Commands

| Command | What it does |
|---------|---------------|
| `accounts set <label>` | Force every supervised session onto `<label>`; refused where `ACCOUNTS_PINS=0` |
| `accounts pane set <label>` | Pin only the current terminal pane to `<label>`; refused where `ACCOUNTS_PINS=0` |
| `accounts pane clear` | Return the current pane to the global policy |
| `accounts auto` | Clear global and pane pins, then route each new session to the freshest account; running ones stay until theirs cannot carry them |
| `accounts fable` | Switch live supervised sessions to Fable while headroom is available |
| `accounts status` | Mode, the route order, per-account 5h/7d/Fable headroom + ⚠login flags |
| `accounts lead` | One line naming where new work on this machine goes now, Claude or Codex: `claude <label>`, `codex <label>` or `none` |
| `accounts prefer [codex\|claude\|auto]` | Set which kind of account `accounts lead` tries first, writing `ACCOUNTS_PREFER` into `~/.claude/statusline.conf`, and print `prefer: <kind>`; bare, print it |
| `accounts schedule` | List the board schedule's windows and what the board shows now |
| `accounts schedule add <days> [HH:MM-HH:MM] [--show all\|<label,...>]` | Add a window: days such as `sat,sun` or `mon-fri`, hours in the board's zone (all day when omitted), and the local accounts it shows (`all` by default). The first window holding the current day and time decides the board; outside every window `ACCOUNTS_HIDE_OTHERS` and `ACCOUNTS_HIDE` apply |
| `accounts schedule remove <n>` / `accounts schedule clear` | Remove one window, or all of them |
| `accounts poll` | Refresh dormant stored/native profiles, then poll every routable account |
| `accounts refresh [label]` | Refresh stale file-backed credentials without a browser |
| `accounts mint <label>` | Mint + vault a 1-year token for headless jobs |
| `accounts tokens` | List minted tokens and expiry |
| `accounts sync` | Converge the token vault with a second machine |
| `accounts move <label> --to <host>` | Move an account to `<host>` over ssh (`--from <host>` pulls one here): import on the destination, then forget on the source; a failed import leaves the source untouched. Sessions live on the account move off it on their own |
| `accounts login --box <host> <label>` | Log a box in to `<label>` on its own: a fresh `claude auth login` runs in a tmux session inside the box's profile, the URL prints here, the code you paste here goes to the box over stdin, and the box's `accounts register` records the login as the account it resolves to. No credential leaves either machine. A bare `--box` (`accounts login <label> --box`) uses `ACCOUNTS_BOX`, else the first `ACCOUNTS_SYNC_HOSTS` entry. Needs a terminal |
| `accounts register <label>` | Record the login already in `<label>`'s profile as the account it resolves to, refusing an account another label holds; `login --box` runs it on the box |
| `accounts export <label>` / `import` / `forget <label>` | The pieces `move` is built from: `export` writes the account as JSON to a pipe (never a terminal), `import` installs it from stdin, `forget` removes it and keeps the profile directory. `forget` refuses the pinned account; live sessions on it reroute first (up to 60s), and if any stay the account is put back. `export` and `import` refuse to run outside `move`: a copied login races the original over refresh-token rotation and signs one machine out, so a second machine logs in on its own with `login --box` |
| `accounts pick-env` | Emit `CLAUDE_CONFIG_DIR` and account metadata |

Codex uses its own command because the two CLIs expose different auth and quota
interfaces:

| Command | What it does |
|---------|---------------|
| `codex-accounts register [label]` | Register the current authenticated Codex home |
| `codex-accounts login [label]` | Authenticate another ChatGPT account in an isolated home |
| `codex-accounts auto` | Route supervised sessions to the account with the most headroom |
| `codex-accounts set <label>` | Pin supervised sessions to one account |
| `codex-accounts status` | Show the mode and each account's quota windows |
| `codex-accounts poll` | Refresh quota through Codex app-server without an inference |
| `codex-accounts pick --poll` | Poll and print the account selected by the current policy |

Codex requires `cli_auth_credentials_store = "file"` and this SessionStart hook:

```toml
[[hooks.SessionStart]]
command = "if [ -x \"$HOME/.local/bin/codex-account-session\" ]; then exec \"$HOME/.local/bin/codex-account-session\"; fi"
```

The hook binds each thread to its routed label so the statusline stays correct
when concurrent sessions use different accounts. Automatic handoffs require a
fresh weekly usage reading strictly above 80% and another account whose binding
usage is at least 15 points lower. Poll errors, missing or stale weekly readings,
and short-window usage alone do not trigger a handoff. A hard `codex-accounts set`
pin moves the thread on the next supervisor check.

### Codex stops at its week

Codex is never used past its week. Andrew, 2026-12-26 9:38pm PST: "ya never allow
codex to be used after the 100% on the week". Neither credits, a prepaid balance
included, nor a `codex-accounts set` pin reopens an account before its reset. The
stop is at a reading of 99%: readings come in whole points and up to a minute late,
and the fastest burn on record moved the week 0.6 points a minute. A shorter window
keeps its own rules, a prepaid balance past it included.

The router refuses such an account everywhere. On a Linux machine whose Codex is the
npm install under `/opt/npm-global`, `codex-guard` (`bin/codex_guard.py`) also holds
every start that does not go through the router:

- **Starts.** The guard stands at the npm `codex` command and runs the real Codex
  behind it. A command that can call the model needs a reading of its account's week
  at most a minute old, and takes one itself when there is none. A spent week, a
  reading it cannot get, or a home no account owns exits 75 with the reason and the
  reset. `login`, `--version`, `mcp`, `features` and the like always run.
- **Running sessions.** The `claude-codex-guard` user service looks every 2 seconds
  and ends every Codex that can call the model once the week is spent, nested ones
  and copies run from an npx cache included. It reads the usage board, polls when
  that is over 30 seconds old, and counts the streams of running sessions too: the
  highest figure of the same week wins.
- **A gap in readings.** A running session goes on through a gap for one minute per
  point left before 99%, and never past five minutes.
- **Lanes.** Before it ends a run whose environment names a `PHOTON_HANDOFF_DIR`, it
  writes why, and the commands the run had going, to that lane's `progress.md`, and
  the reason to `codex-ended`.
- **Updates.** An npm install puts its own link back over the guard; the service
  replaces it at its next look.

| Command | What it does |
|---------|---------------|
| `codex-guard status` | Say whether the guard is in place, and whether each account may start |
| `codex-guard install` | Put the guard at the npm command (`install-account-router.sh` does this) |
| `codex-guard behind` | Print the Codex behind the guard, for a script that reads its config and calls no model |
| `codex-guard remove` | Give the npm command back to npm |

Inside Claude Code, prefix these with `!` (for example,
`!accounts set acme-max`). Set `"respondToBashCommands": false` in
`~/.claude/settings.json` so the switch does not trigger an LLM response.

## The router

`claude-router.py` supervises interactive sessions. It reserves the selected
account, watches the active model's quota windows, and resumes the exact session
under another isolated profile before a window is exhausted. The shell never
regains control during a handoff. Changing to Fable mode also moves running
supervised sessions to Fable in place — except a session you explicitly put on
another model (a `--model` launch flag or a live `/model` switch), which stays
there until you switch back to `/model fable` or re-run `accounts fable`. A
live switch to the fallback model itself (Opus by default) is read as the
fallback, not a pin: the session already retries Fable each turn. If
every Fable-capable account is gated, the same session resumes on Opus using the
safest general-model account. Chasing Fable never moves a session onto an
account already at the departure wall, which would hand it straight back. A Fable session that exhausts its window on the
account it is on falls back to Opus inside the running process and returns to
Fable on its own when the window resets; only a move to another account
restarts the session.
Minted long-lived tokens remain outside `~/.claude`
(`~/.accounts/vault.json`); archival copies only session JSONLs from
`~/.claude/projects`.

## Which accounts take work first

`ACCOUNTS_ROUTE_ORDER` in `~/.claude/statusline.conf` names the accounts the
router spends first, as label patterns, the group routed first leading. It is
read on this machine only, at every launch and handoff. Unset, every account is
in one group and the router sends work to the account with the most room per
live session.

Andrew, 2026-11-16 3:28pm PST: "max accounts should be burned down first",
"before team accounts". A machine with both kinds sets:

```bash
ACCOUNTS_ROUTE_ORDER="acme-max*"
```

- **Groups.** A label joins the group of the first pattern it matches
  (shell-style `*`, `?` and `[...]`, case-sensitive). A label no pattern matches
  goes in a last group, after them all.
- **Only an account that can take the work is ranked by its group:** under 80%
  of its five-hour window and under 90% of its week, the same ceilings a row
  must clear to receive work without the order. A plan with no five-hour limit,
  such as Max, counts as 0% there, so only its week limits it. An account past
  either ceiling goes in the last group, so a nearly spent account is never
  chosen for its group alone.
- **A new session** goes to the first group with an account that can take the
  work. Within a group, the most room per live session first: an account's
  room is the tighter of its five-hour room (to 80%) and its weekly room (to its
  own weekly ceiling), divided by the sessions on it from the router's leases
  plus the one being placed. Sessions placed between two polls, which move no
  figure, so spread across the accounts with room instead of piling onto the
  one that looked best at the last poll.
- **A handoff** off an account at its 90% departure wall goes to the first group
  whose best account can take the work and buys the 15-point handoff margin, by
  that room, so a figure that moved a point never moves a session. A group
  whose best account can't falls through to the next. The pick is made under
  the lease lock, counting each session that moved before it, so a crowd that
  reaches a wall together spreads over every account with room instead of
  moving as one.
- **No account under those ceilings:** the last resort takes the most runway
  per live session under the 97% hard wall, as it does without the order.
- **Fable.** A Fable session goes to the first group with Fable headroom, lowest
  Fable use first within it, and Fable mode's preference ranks the same way.
- **A running session is never moved because an earlier group has room**, but for
  a lane on a [last-resort account](#an-account-used-only-when-the-others-are-out). It
  moves only at its departure wall, its Fable wall or a pin, or once its prompt
  cache has gone cold on an account that is out for the day (below). Once the
  first group is spent and work spills to the next, sessions there stay until
  their own wall; new sessions go back to the first group as soon as one of its
  accounts can take work again, such as after its weekly reset.
- **A pin outranks the order** (`accounts set`, `accounts pane set`,
  `ACCOUNTS_PIN`).
- `accounts status` prints the order in force, for example
  `order: acme-max* → rest, most room per live session first within each`, and lists the
  accounts in that order. The status line's `✓ best next` marker follows it
  too.

## Spending accounts evenly over their week

`ACCOUNTS_PACED` in `~/.claude/statusline.conf` names accounts this machine
spends a day's share of at a time, as label patterns, so each one's weekly
allowance is used up close to its own reset instead of burned early or left to
expire. The patterns name Claude accounts and, by the same labels, the
machine's Codex accounts (`codex-accounts status`). Unset, nothing is paced and
routing is unchanged.

Andrew, 2026-11-23 1:02pm PST: "make sure that it is drawing from the two
claude team and the codex team"; 1:14pm PST: "we need codex in there too", "it
needs to be used".

```bash
ACCOUNTS_PACED="acme-team-*"
```

Andrew, 2026-12-17 12:56pm PST: "idk id just like to make sure that the team
accounts drain to 0 around the time that the week is up - and pace it per
weekday in a thoughtful way - and use up whatever max is availbe when teams are
drained for the day", then "like i dont want team accounts to have anyutjhing
left before the weekly reset".

- **Each paced account gets its own share of each day.** The unit is points of
  weekly allowance: one point is 1% of an account's week, read from its
  `seven_day` usage, or for a Codex account from the usage window that spans a
  week (10080 minutes, `primary` or `secondary` depending on the plan). A Codex
  account counts apart from a Claude account of the same label. An account's
  share of today is what it has left, spread over the hours from now to its
  finish by how much work the machine does in each hour, today's part of it:
  `(100 − used) × work(today's hours) ÷ work(hours to finish)`. Its finish is
  its weekly reset less `ACCOUNTS_PACED_LEAD_HOURS` (default 18), so it runs out
  a little before the reset rather than after: a point left at the reset is
  lost, an hour spent walled before it only sends work to another account. The
  day's budget printed by `accounts status` is the sum of the shares. Each
  midnight the shares are worked out again from what is left, so a day that
  ran under raises the days after it and a day that ran over lowers them.
- **The work in an hour** is weighed against a weekday daytime hour's 1:
  `ACCOUNTS_PACED_WEEKEND` for a Saturday or Sunday hour (default 0.05),
  `ACCOUNTS_PACED_NIGHT` for an hour in `ACCOUNTS_PACED_NIGHT_HOURS` (default
  0.15 for `2-10`, 2am to 10am local), and both for a weekend night. The
  defaults are this machine's own: over the 16 working days from 2026-11-30 to
  2026-12-16 a weekend day did 3% of a weekday's work and a night hour 15% of a
  daytime one. So a Friday's share is large, a Saturday's small, and a day
  first read at 3pm gets what its remaining hours are worth.
- **A Codex week not yet started** reports a reset a full week out on every
  poll. Its share is taken from the day's first reading, and later polls that
  push the reset out do not change it.
- **An account takes new work while its burn today is short of its own
  share.** Each account stops at its own share, so one the router prefers, as
  `ACCOUNTS_PREFER=codex` does for the Codex account, cannot take the others'
  days: Codex is tried first only while it is short of its own share, and
  while it is, a launcher that can run either sends its new work there.
- **A Codex account's share opens through the day.** It takes work only while
  its burn is short of what its share holds for the hours up to three hours
  from now, by the same hour weights; the board marks it `[paced, ahead of
  today's pace]` meanwhile. A Claude account's crowd is held back by the room
  it has per session (below); nothing holds Codex passes back before the
  week is spent, and a pass runs
  for hours, so a share open all morning let the morning's passes burn the
  whole day's and the next days' too. On this week's replay, the Codex account
  ran out 93 hours before its reset on the whole-day share and 23 hours before
  on this one, against the 18 hours of lead it is paced to.
- **While any paced account can take work, those that can go first**, ahead of
  `ACCOUNTS_ROUTE_ORDER`, among the ones under the 80% five-hour ceiling, and,
  for a Codex account, the ones the Codex router would route to. A paced Claude
  account takes work up to its weekly wall, 100%, not the 90% ceiling other
  accounts stop at, since it is paced to use all of it. First in line is an
  account that is draining (below), soonest reset first; then those short of
  their share. Within those, the most room per live session goes first, as
  above. A paced Claude account leads only while it has at least one point of
  room for each session it would then hold; past that it takes work in its
  route group like any other account, so both team windows do not fill
  together and send their crowds to the same place at once. A Claude launch
  picks among the Claude accounts; `accounts lead` names the one account,
  Claude or Codex, a launcher that can run either should use, by the same
  order: draining first, then the one furthest behind its share.
- **An account in the last 24 hours of its week is drained.** What it leaves at
  its reset is lost, so its share is all it has left; it leads the other paced
  accounts; and it keeps taking work past its share, up to the same ceilings as
  above. `ACCOUNTS_PACED_DRAIN_HOURS` sets the window; `0` turns draining off.
  The board marks it `[paced, draining]`. Andrew, 2026-12-02 7:08pm PST, on a
  team account that reset with 16 points unused and another a day from its
  reset with 23 left: "have they been burning down at the right rate eacah
  day?", "fix that shit".
- **An account past its share takes no new work until the next local
  midnight.** New sessions and handoffs go to the machine's other accounts,
  Max ones included, until they cannot take work either. A session already
  running on it stays while its prompt cache is warm: a move rebuilds its whole
  context on the account it lands on, since the cache is not shared between
  accounts. Moving every running session off at once paid that rebuild for
  each one and herded them onto one account.
- **A session whose prompt cache has gone cold leaves an account that is out
  for the day.** Under `accounts auto`, a session whose transcript and
  subagents have written nothing for an hour, the prompt cache's lifetime,
  rebuilds its context on resume wherever it runs, so a move costs it nothing
  extra. It moves when its account is past its share of the day or excluded, or
  its login or plan is dead, and for no other reason. It moves to the account a handoff would pick, with
  no prompt, so it resumes idle; one with a background shell or a Workflow in
  flight stays, and so does one that could not go on there as a copy (below),
  which is looked at again after half an hour. Andrew, 2026-12-17 1:43pm PST:
  "also switching all the time feels insane too", "like that costs a ton in
  tokens", "because cahche isnt shared between accounts".
- **A team account that opens up takes the next new sessions, and no running
  one.** A window reads as empty from the minute it resets, before the next
  poll, so the next launch goes there. Five minutes past the reset, only a poll
  since it proves the room for another launch; a session already there stays. A
  session running on another account, warm or cold, stays until that account can
  no longer carry it.
  `accounts auto` moves no running session either; `accounts set` still moves
  them all. Andrew, 2026-12-23 12:29pm PST: "it should be sort of like a
  router, right? It shouldn't globally reset everything to Max or globally
  reset everything to Team."
- **The pool takes Claude sessions again when nothing else can.** Once no paced
  Claude account can take work and every other account on the machine is
  walled (past its five-hour or weekly ceiling), the paced accounts take work
  past their share rather than leave a session with nowhere to run; the board
  marks them `[paced, past today's share]`. A Codex share left over does not
  count here, since a Codex account cannot run a Claude session. They step
  back as soon as another account has room. A machine with no other account
  at all keeps the stop: the router does what it does when every account is
  walled. Andrew, 2026-12-03 1:41pm PST: "if the max account burns out - and
  we're past the daily cap for teams - does it fallback to team? it should".
- **A day starts at local midnight** in the zone the status line shows times
  in (`STATUSLINE_TZ`, `~/.claude/statusline-tz`, `TZ`, else Pacific), never a
  server's UTC clock.
- **A weekly reset during the day** adds the fresh week's share for the rest of
  the day, counted from the reset; what the old week burned before it still
  counts.
- **Burn** is the rise in each account's weekly use since the day's first
  reading, at every reading: each `accounts poll` and each router check. Work
  done between two readings shows at the next one.
- **Each finished day is kept** as one line of `~/.accounts/pacing-history.jsonl`:
  that day's ledger, with each account's first and last weekly reading, its
  share and its reset. A day's burn against its share, and what an account had
  left at its reset, are read from it.
- **The day's first reading is kept** in `~/.accounts/pacing.json`, so a
  restart keeps the count. Pacing turned on, or the ledger lost, mid-day budgets
  only the rest of that day. An unreadable ledger is kept aside as
  `pacing.json.corrupt.<time>` and the day counts from then.
- **Bad data never blocks an account.** A paced account that can take work but
  has a stale weekly figure (no good poll for 3 hours, Claude or Codex; a failed
  Codex poll keeps the last good figure beside its error) or no weekly reset
  leaves the machine routing as if unpaced until it reads again, and
  `accounts status` says so. A stale figure at 100% with its reset still ahead
  counts as it is, since a week's use cannot fall before its reset: an account
  last seen at its wall stays out, and the others stay paced. An account that needs a login, or is excluded, is
  left out of the pool.
- **A pin outranks pacing**, as it outranks the order.
- `accounts status` says in plain words why the pool is open or held back:
  `paced: acme-team-* — first, each while short of its share of today, paced to run out at its own reset; today's budget 19.5 points, 3.2 burned, 16.3 left`;
  once none can take more,
  `paced: acme-team-* — each has used its share of today (today's budget 19.5 points, 20.1 burned); new work goes to the other accounts until Thu 12:00am PST`;
  and, when nothing else can take a Claude session,
  `paced: acme-team-* — no other account can take a Claude session, so each takes work past its share of today until one can (...)`.
  Each account in the pool is flagged `[paced]` while it takes work,
  `[paced, out for today]` once it has burned its share, `[paced, draining]`,
  or `[paced, runs to its wall]` (below). A paced
  Codex account is listed below the Claude ones as the board names it,
  `acme-team-1-codex`, whatever its reading, at 100% or failed.
  The board's snapshot carries, for each account in the pool, whether the
  router would give it work now, so the account board, here and on a machine
  that shows this one as a remote board, colours each paced account's name:
  green while it can take work, red once it cannot, because it has used its
  share of today or is past the ceilings above (a Claude account at 80%
  five-hour or at its wall, a Codex account the Codex router would not route
  to). The snapshot's `pacing.shares` holds each account's `burned` and
  `share` for today, and `pacing.runs_to_wall` the accounts burning
  their whole week on purpose. An account outside the
  pool keeps its usual name colour, and so does a paced one whose row is stale
  or whose board is too old to trust, since its figures cannot say. The board
  writes no pacing text; a machine that cannot pace ends its machine line with
  `not pacing: <why>`. The budget and burn are in `accounts status`. The
  `✓ best next` marker on the older account table, without
  `SHARED_ACCOUNT_SNAPSHOT=1`, does not follow pacing.
- `accounts lead` prints `claude <label>` or `codex <label>` for the paced
  account first in line while one can take work; otherwise `claude <label>`
  for the account `accounts status` names under `general:` if it is short of
  100% on both windows; otherwise `codex <label>` for the account the Codex
  router would pick, leaving out a paced-out one; otherwise `none`. With
  `ACCOUNTS_PACED` unset that is: Claude when it has room, else Codex when it
  has room.
- `ACCOUNTS_PREFER` (`accounts prefer`) changes that order. `codex`: the paced
  Codex account first in line, else the Codex account the router would pick,
  and Claude, by the same steps as above, only when no Codex account can take
  the work. `claude`: Claude first by those steps, and Codex only when no
  Claude account can. `auto`, the default, is the order above. Pacing still
  decides which accounts can take work; the preference picks among them, so
  `codex` puts the Codex account first only while it is short of its share.
  `accounts status` shows it on its first line as `prefer: <kind>`.

## Running an account to its wall

The router stops giving an account new work at 90% of its week, and moves a
running session off it there, so a week shared with other machines or people
keeps a margin. `ACCOUNTS_RUN_TO_WALL` names, as label patterns, the accounts
that take work up to 100% instead, for one that only this machine spends:

```bash
ACCOUNTS_RUN_TO_WALL="acme-max-1"
```

Andrew, 2026-12-17 12:59pm PST, on which Max accounts should run to 0: one
"drains to 0 is alright", and for the others "90% is fine". Every account it does not name,
one added later included, keeps the 90% ceiling. `accounts status` prints the
setting under the route order:
`to wall: acme-max-1 — take work to 100% of the week; other unpaced accounts stop at 90%`. Paced accounts run to their
wall without it, since they are paced to use all of it.

Named on a paced account, by its board name (a Codex account reads
`<label>-codex`), it lets that one account burn its whole week on purpose: it
drains unpaced, leading the others and taking work whatever its share, and
`accounts status` flags it `[paced, runs to its wall]` until the line is
removed. Andrew, 2026-12-17 1:16pm PST: "ya i manually allowed codex to burn
fully".

```bash
ACCOUNTS_RUN_TO_WALL="acme-max-1 acme-team-1-codex"
```

## An account used only when the others are out

`ACCOUNTS_LAST` names, as label patterns, the accounts a session is placed on
only when no other Claude account can take it, such as one another machine
also spends:

```bash
ACCOUNTS_LAST="acme-max-3"
```

Andrew, 2026-12-27 3:38pm PST: "make sure that it's only used after the team
accounts are fully drained. As soon as the team accounts are back to be able to
be used (when their 5-hour reset timer is lifted), it should automatically switch
back to the team accounts."

- **It opens** once every other account is out: signed out, excluded, or at its
  wall, which is 97% of the five-hour window or its own weekly stop. A paced
  account past its share of the day still has quota, so it takes the work first,
  and so does one between the 80% ceiling and 97%. The setting outranks
  `ACCOUNTS_ROUTE_ORDER`, and `accounts lead` follows it. A forced pin
  (`accounts set`) outranks the setting.
- **A reading that is missing or over 3 hours old keeps it closed**, since it does
  not show the other account is out. So does a conf file that could not be sourced
  in time: the line is then read from the file's text, which takes a plain
  `ACCOUNTS_LAST="..."`.
- **It keeps the ordinary stop:** no new work past 90% of its week unless
  `ACCOUNTS_RUN_TO_WALL` names it. Being paced does not lift that.
- **Only a session that needs a turn goes there.** One at its wall between turns,
  with no message queued and no subagent or Workflow running, stays open where it
  is, and is not held either: its next turn moves it. A session leaving at the 90%
  departure wall goes only to another ordinary account; without one it runs on to
  its wall.
- **It closes the moment another account can take a session**, and new sessions go
  there. A lane (`PHOTON_HANDOFF_DIR` set) running on it goes back by itself once
  its turn has ended and it has no message queued and no background shell, subagent
  or Workflow running. That is the one move made only because an account opened up.
  A lane that has reported stays, since it needs no more turns, and so does a
  session outside a lane.
- **A lane goes back only to an account with 3 points of room for it and for each
  session already there**, placed under the lease lock like any handoff. A fresh
  five-hour window takes 26, spread over the accounts that opened, and one that is
  filling up takes none, so a lane is not sent to a wall it would leave again within
  minutes. One with nowhere to go asks again every minute. After going back it can
  return to the last resort only once every other account is out again.
- **It goes back by the rule of any move** ([below](#being-told-the-session-was-moved)):
  as a copy to a Max account, and by a fresh start from its `brief.md` to a team
  account, since a session that ran on a Max account is never copied to a team.
  Resuming the team's original transcript instead would rebuild the whole old
  conversation and still lack everything since the move. The router cannot ask for
  a note as it moves a lane, so it asks on arrival: the first message on the last
  resort tells the lane to bring `progress.md` up to date before it ends any turn.
- `accounts status` prints one line, for example
  `last resort: acme-max-3 — closed: acme-team-1 still has quota`. The
  `✓ best next` marker on the older account table does not follow the setting.

## Naming this machine

`LOCAL_MACHINE_NAME` labels the local table with a bold machine line, the same
way a remote board is labeled by its own name below it, so a board with several
machines on it reads as "whose numbers are these" at a glance instead of by
position alone. Each machine line carries the table's column names, so the
board needs no column header line of its own; the name column is as wide as the
longest machine or account name.

```bash
LOCAL_MACHINE_NAME="laptop"
```

```
■ laptop        5h   reset   week   fable   reset
* Work         84%   2h15m    51%     80%      2d
· Personal      0%       —   100%      8%     23h
■ devbox        5h   reset   week   fable   reset · 1m ago
```

Unset by default: the local rows keep the `acct` column header line above them,
and a remote board's machine line still carries its own column names.

## Remote account boards

One machine's board can appear under another's. The remote machine runs this
same router over its own accounts and polls itself; this machine copies the two
files that poll publishes and renders them below its local table.

```
■ laptop        5h   reset   week   fable   reset
* Work         84%   2h15m    51%     80%      2d
· Personal      0%       —   100%      8%     23h
■ devbox        5h   reset   week   fable   reset · 1m ago
· Team-1       12%   3h40m    26%      4%      5d
· ▸ fix-cache        running · Team-1 · #412 ☀️
·     review loop 14/15 agents · 12m
```

On the machine being watched, install the router and let its poller run:

```bash
./install-account-router.sh          # picks launchd on macOS, systemd on Linux
loginctl enable-linger "$USER"       # Linux: keep the timers up after logout
```

On the machine doing the watching, name the boards in `~/.claude/statusline.conf`:

```bash
REMOTE_ACCOUNT_BOARDS="devbox:devbox"                        # <name>:<ssh-host>
REMOTE_BOARD_UP_DEVBOX='out=$("$HOME/.local/bin/devbox-cli" status 2>&1); case "$out" in *"state: running"*) exit 0;; *"state: "*) exit 1;; *credentials*|*"sso login"*) exit 2;; *) exit 3;; esac'
```

Mechanics, and the reason they are worth knowing:

- **`accounts poll` does the pulling, not the renderer.** It fetches
  `~/.accounts/statusline-snapshot.json` and `~/.codex-accounts/usage.json` over
  SSH (`BatchMode`, short `ConnectTimeout`, hard overall timeout) into
  `~/.accounts/remote/<name>/`. Every renderer reads only those local copies, so
  no render ever blocks on the network.
- **Credentials never cross.** Only percentages, reset times, labels and plan
  names are in those two files, and token-shaped keys are dropped on arrival.
- **Freshness is stated, not implied.** Numbers younger than
  `REMOTE_BOARD_MAX_AGE` (default 900s) render as current; older or failed pulls
  keep the last numbers, dimmed, with their age. Nothing is ever shown as zero
  because a pull failed.
- **The up-check's exit status is a four-way answer.** The check runs as
  `bash -lc` under the poller's environment, so give it absolute paths.

  | Exit | Meaning | Poller | Row |
  |------|---------|--------|-----|
  | `0` | up | pulls | `<name> · <age> ago` |
  | `1` | down | never contacts the machine | `<name> · stopped` |
  | `2` | the check's own login expired | pulls anyway | `<name> · login expired · <age> ago` |
  | other, or a timeout | the check could not tell | pulls anyway | `<name> · <age> ago` |

  Only `1` stops the pull, so a check that fails for any other reason never
  reports a running machine as stopped. `cmd | grep -q running` does not meet
  this contract: it exits 1 when `cmd` failed and printed nothing. Match the
  output instead, as in the example above: a line that says running is `0`, any
  other state line is `1`, a login error is `2`, anything else is `3`.
- **Codex rides along.** The same pull carries the remote Codex quota rows,
  which appear in this machine's Codex statusline and `codex-top`, and under the
  board's Claude rows as `<Label>-codex`: the weekly figure and its reset, with
  dashes in the 5h and fable columns.

## Unattended jobs on a board

A board that runs unattended Claude Code sessions publishes them too, and they
render under its account rows: one line per job, and under a running job one
line per workflow that still has agents out.

On the board, each job is a tmux session working out of `~/handoffs/<slug>/`.
The `jobs-publish` timer installed with the router rewrites `~/handoffs/jobs.json`
every 30 seconds, and `accounts poll` here copies it alongside the two board
files.

- **State is observed, not reported.** A job is `running` while both its tmux
  session and the router supervising it (or, on a Codex pass, its `codex`
  process) are alive, `held` while that router is
  waiting for a window to reset (with the time it resumes), `done`, `blocked`,
  `paused` or `stopped` once its `report.md` says so: the first `status:` line in the
  first 10 lines decides, and only `done`, `blocked`, `paused` or `stopped` there is a
  report (`status: paused` is a lane its owner told to wait, drawn blue rather than
  blocked's red; `status: stopped` is what `handoff.sh stop` writes). A report whose
  status line says `working`, or that has none, has not reported, and the job
  reads by its session as before. It is `gone` otherwise. A wedged session cannot claim to be healthy.
- **A Claude screen the pane reader cannot name for two minutes reads as `prompt`.**
  A question Claude Code asks before it starts is such a screen when its wording is
  new, and a lane waiting at one is not working.
- **A session outliving its router reads as `gone`, not `running`.** The router
  writes `/tmp/claude/account-router-<pid>.json` from launch, and that file
  outlives the process. The file is live only while the pid in its name runs a
  process that started before the file was last written, so a pid the system
  hands to a new process later does not revive it. A tmux session sitting at a
  bare shell after its router exited used to publish as `running` forever.
- **A failed read of the board machine never reads as a lane that ended.** When
  tmux, the process table or a lane's own files cannot be read in time, as on a
  box out of memory, the row keeps its last state, dimmed, with `reads failing 3m`
  saying for how long, or `unknown` when the board has no last state the reads
  that did answer allow. A lane reads `gone` only from a tmux read that answered.
- **A lane just sent reads `starting`, not `gone`.** The sender writes the
  lane's `job.json` before it starts the lane's tmux session, so for its first
  five minutes a lane no publish has yet seen a session for reads `starting`.
  Once a publish has listed its session, a lane whose session ends reads `gone`
  at once, and one sent again under the same name starts over.
- **A job's router is found by its tmux pane, not its directory.** A router, or
  a Codex process, belongs to a job when its pid descends from a pane of the
  tmux session named for the job's slug. A session that `cd`s into another repo
  still reads as `running`, and a router under another pane, or under none,
  never counts. Every lane runs in that session, so a job whose session has
  ended has no router to show.
- **A PR's verdict shows only for the head it was given on.** The row names the
  lane's newest PR and the review bot's verdict emoji when the bot gave it on the
  PR's current head commit, read from GitHub on every publish. A verdict on an
  older head reads `verdict stale` instead, and `conflicts` (the PR conflicts with
  its base) and `N unpushed` (commits in the lane's worktree no remote holds, or
  held before a squash or rebase replaced them) say what else keeps the PR from being ready.
- **Moves between accounts show only when a lane is bouncing.** A running lane's
  row says `N handoffs in 1h` when its router moved it more than twice in the
  last hour; one or two moves an hour is the router riding account walls.
- **Workflow progress comes from Claude Code's own journals.** A workflow counts
  as running when agents it started have no result yet and the job is still
  running. `14/15 agents` is agents finished over agents started.
- **A board with a running job is pulled every 30 seconds** instead of
  `REMOTE_BOARD_PULL_INTERVAL`, and drops back when the last job stops.
- **A job shows where it belongs.** `job.json` may carry `origin_session`
  (the sender's Claude Code session id), `origin_pane` (the first 12 hex of
  the SHA-256 of `tmux:<server>:<pane>`, `iterm:<session uuid>` or
  `term:<TERM_SESSION_ID>`) and `origin_lane` (the sending session's name, which
  agent-workflows' `handoff.sh send` records). A job the lane list gives to a lane,
  by its slug or its PR, renders only in that lane (Lanes, below). Any other job
  renders in the lane that sent it, and in the session or terminal pane that
  sent it, so it follows the pane across `/clear` and new sessions and stays off
  every other pane. A job with no sender shows everywhere.
  `REMOTE_JOBS_SHOW_ALL=1` lists every job and marks this pane's own with
  `← this session`.
- **Recently finished jobs stay visible for half an hour**, showing their state
  and age, then drop off. A `held` job stays on screen however long the hold
  lasts — it has not finished — and reads `held · resumes 10:20pm PDT` in the
  reader's own time zone. A `blocked` or `paused` job stays too: it is waiting on someone. `REMOTE_JOB_NAME_MAX` (default 20) caps the name so a
  long branch cannot widen the table.

## Lanes

A lane is a long-running session named for its work (`claude --name infra`, or
`/rename infra` in a session started by hand). Its status line shows the lane
and the PRs it owns on one row, whatever branch its checkout is on:

```
lane    agent · 29 PRs · #8882 #8879 #8878 #8877 #8680 #8594 #8593 #8283 #8218 #7188 +19 more
```

- **The list is keyed by lane name**, in `~/.accounts/lanes.json`, so it outlives
  every relaunch, handoff and pane. A session with no name, or a name no lane in
  the list has, shows no `lane` row.
- **An item has one owner.** `lane-own give <lane> <item>...` takes each item from
  whichever lane held it; `lane-own drop <item>...` takes it from every lane;
  `lane-own show [lane]` lists them. An item is a PR (`owner/repo#123`, its URL,
  or a bare `123` in the current repository or the one `--repo owner/repo`
  names), a ticket (`ABC-123`, upper case), or an unattended job
  (`photon:<slug>`).
- **The file can be edited by hand**, in the form `lane-own` writes: lower case
  lane names and `owner/repo#<number>` keys, upper case ticket ids, each a list
  of strings. `lane-own` takes a lock, and refuses a file in any other form,
  naming the field, rather than rewrite it. The status line reads such a file as
  best it can: a field of the wrong type is skipped and the rest still shows, and
  a file that does not parse says so on the `lane` row.
- **PR states are read on the account poll**, never on a render: one GraphQL
  query for every listed PR, at most every 90 seconds; `lane-own give` reads at
  once a PR no read has covered yet. States land in `~/.accounts/lane-prs.json`.
  A PR GitHub reads as merged or closed leaves the list. With no PR listed, no
  call is made.
- **Each open PR has one state**, the first that holds, in this order: queued
  (in the merge queue), auto-merge on, draft, conflicts, checks failing, changes
  requested, checks running, approved, open.
- **The row lists PRs in the order a lane acts on them**, each number in its
  state's color: checks failing and conflicts (red), changes requested (orange),
  checks running (yellow), approved (green), open (cyan), auto-merge on (green),
  queued (magenta), draft (dim), then not found (red: GitHub has no such PR) and
  not read yet (dim: no read yet, or a state this version does not know). Within
  a state, PRs keep the list's order. A PR in the session's own repository reads
  `#123`; one elsewhere, `<repo>#123`.
- **The row never wraps.** PRs that don't fit the status line's width end it as
  `+N more`; the ones cut are the least pressing. `lane-own show <lane>` lists
  every PR with its state, and the lane's tickets, which the row doesn't draw.
- **States the poll stopped refreshing say so**: `states 25m old` once the last
  successful read is more than ten minutes old, and `states never read: <why>`
  when no read has succeeded. `lane-own show` prints the last read's error.
- **A lane sees its unattended jobs**: a job whose slug or PR the list gives
  the lane, and any job the list gives no lane that the lane sent. A job the
  list gives a lane shows in that lane alone, even one with no sender.

## Being told the session was moved

A cross-account move stops the running process and relaunches it on `--resume`.
Claude Code adds "Continue from where you left off." only when the transcript
ends mid-turn, so a session that was idle between turns never learns it moved —
and any in-process workflow or subagent died with the old process. The relaunch
carries a first message naming the accounts, the reason, and what was lost, so
an unattended session can restart what was in flight.
`ACCOUNTS_HANDOFF_NOTICE=0` turns it off; the setting is read at each handoff. A
session with no transcript to resume never gets one.

Claude Code asks a person before it resumes a session on an account that does not
own it, so the supervisor settles that before the relaunch. It reads the owners
Claude Code recorded in the session's transcript and in every session it was copied
from, and compares their organizations, never account names, with the target's:

| Move | What happens |
|---|---|
| To the account that owns it now | resumes as it is |
| Within one organization | goes on as a copy under a new session id |
| From a team or another Max account to a Max account | goes on as a copy |
| Any other, or an owner that cannot be read | a lane (`PHOTON_HANDOFF_DIR` set) starts fresh from its `brief.md`, told to read its notes, `git log` and `git status` first; any other session shows Claude Code's question |

A session that ever ran on a Max account is therefore never copied to a team. The
original transcript is left as it was, and the first message says that every agent
and Workflow the session was running is dead. A copy that fails shows the question.
A lane that starts fresh after it has reported is told so and waits, without its brief.

A copy to another organization needs every organization that owned the session to
still have an account on this machine. `accounts forget` and `move` drop the
account before its sessions reroute, so a session on a removed Max account is not
copied.

The stop ends the Claude process alone. Claude Code's own exit, on the SIGTERM a
graceful stop sends, kills every background shell the session started, builds
and test runs included, so the supervisor never lets it run: it waits for the
transcript to sit untouched for 2 seconds (Claude appends a line up to half a
second after making it; at most 15 seconds), sends SIGKILL to that one process,
and writes the terminal reset Claude would have written. The background shells
keep running and keep writing their output files. Claude Code marks them stopped
on resume and sends no completion notice for them, so the notice names each one
left running, by task id, pid and output file.

Claude Code will not start in a directory that no longer exists, but a running
session keeps working after its directory is removed (a lane that cleaned up its
own worktree). The supervisor then treats every account as unable to take the
session, since no other directory is the session's own and a path re-created at
the same place may be another checkout:

- No planned move is made: the session works on until it exits. A wall is
  handled as when no account is free: the session runs on, or stops under
  `ACCOUNTS_STRICT_QUOTA=1` or `ACCOUNTS_HOLD_FOR_RESET=1`.
- A hold ends at its next wake (two minutes past the soonest reset, or 15
  minutes at most) instead of resuming.
- When the session ends on a limit another account could take, it is not
  relaunched. A Fable wall the child crossed itself, on the fallback model the
  supervisor gave it, is no limit here.
- The session's lease stays on the account it runs on, so `accounts forget` or
  `accounts move` of that account waits up to its timeout for the session to
  end, and refuses if it has not. Under `ACCOUNTS_STRICT_QUOTA=1` or
  `ACCOUNTS_HOLD_FOR_RESET=1` the forget is a wall like any other: the session
  stops and the forget completes.

Each of those endings (the stop, the hold, the limit exit) and a move whose
directory goes while the child is being stopped print one line naming the
`claude --resume <id>` to run from an existing directory, or no id when the
supervisor finds no saved transcript for it (a held `claude -p` launch never
names one). A supervised launch from a removed directory exits with the same
line; a `claude -p` launch that is not held leaves the refusal to Claude.

A move that is not a plan wall (an `accounts set`, a mode change, a Fable
departure) waits while the session has a Workflow in flight: a run its
transcript launched whose transcript directory exists and whose completed state
file does not. The supervisor records the wait in its state file as
`pending_handoff` (target label, since when, the run ids) and moves once the
runs finish or `ACCOUNTS_HANDOFF_GRACE_S` (default 1800) has passed. A wall
moves at once, and so does a session whose account was removed (`accounts forget`
or `move`): its login is gone, so waiting for the runs is moot. Whenever a move does stop runs, the notice names each run id and
script path and the `Workflow({scriptPath, resumeFromRunId})` call that resumes
it, so the relaunched session picks the work up from the agents that finished.

`accounts brief <session-id> --prompt "<one line>" [--model <model>]` leaves a
session its next relaunch's first message and model, written to
`~/.accounts/handoff-briefs/<session-id>.json`. The supervisor uses it once, on
the next handoff of any kind: the prompt follows the notice, and the model
replaces the one the session was running. Write one before a planned switch
(`accounts set`) so an unattended session resumes its work on the model you
want, with nothing typed into the terminal. The prompt a session was launched with stays behind on a
relaunch that resumes — it is already in the transcript, and a second prompt
beside the notice makes the CLI submit neither.

