# Architecture

## Two layers

```
                            ┌──────────────────────┐
                            │   statusline.sh      │
                            └─────────┬────────────┘
                                      │ reads
              ┌───────────────────────┴────────────────────────┐
              ▼                                                ▼
      HISTORICAL ATTRIBUTION                         LIVE STATE
      (engine + cache + summary)                     (probe on render)
                                                     bin/live-state.py
      bin/scan_tokens_core.py
      bin/scan-tokens*.py / .sh                      reads:
      bin/account-usage-summary.py                     ~/.claude/account-resets.json
      bin/derive-cap.py                                ~/.codex/state_5.sqlite
                                                       $AGENT_SESSIONS_PATH
      writes:
        ~/.claude/token-scan-summary.json            outputs (modes):
        ~/.claude/token-scan-cache.json                kv | --render | --json
        ~/.claude/usage-ledger.json (durable)

      knows: per-request work/personal split          knows: this-instant 5h%,
             across both backends, payer attribution,        codex rate_limit %,
             today/lifetime/challenge windows,               remote agent activity
             codex rate_limit per session

      doesn't know: remote agents (laptop only)      doesn't know: historical
                                                                    attribution
```

The two layers answer adjacent questions:

- **Historical** — "of all the tokens I've spent this week, how many were work tokens paid by my work plan?" Slow, accurate, attributes per-request, covers both Claude and Codex.
- **Live** — "right now, how close am I to the 5h cap, and which remote agents are running?" Fast, no attribution, snapshot only.

The engine's `summary.json` includes a `codex` block with the latest `rate_limit` payload Codex emits per turn — the *authoritative* 5h / 7d utilization that `codex exec` mode silently strips. `live-state.py` prefers that signal and falls back to a raw codex sqlite token sum when no engine summary exists. Planned: pull the remote host's sessions to the laptop so its work is also visible to scan-tokens.

## Token scan engine — three entry points, one core

```
bin/
├── scan_tokens_core.py          module: parsing, classification, aggregation
├── scan-tokens.py               CLI:    one-shot full scan (cron / manual)
├── scan-tokens-daemon.py        CLI:    long-running, fed by fswatch events
└── scan-tokens-watch.sh         shell:  pipes fswatch → daemon.py
```

`scan_tokens_core.py` owns all domain logic. The two CLIs (`scan-tokens.py`
and `scan-tokens-daemon.py`) are both thin wrappers over the same core. They
produce byte-identical `summary.json` for the same input — this is a locked
invariant (see `test/test_scan_tokens.py::test_oneshot_and_daemon_once_produce_identical_summaries`).

## Why a daemon

The previous watcher re-exec'd Python on every JSONL change:

```
old: fswatch → bash → exec python → os.walk whole tree → rebuild aggregates → exit
```

Under active streaming (~5Hz per session), this pegged a core and filled
swap. The daemon flips it:

```
new: fswatch ──NUL-delim paths──► daemon
        (once)  boot: full_scan + in-memory Aggregates + per-file cache
        (event) read only appended bytes, incrementally update Aggregates
        (≤1/s)  atomic_write summary.json (small, hot)
        (≤1/30s) atomic_write cache.json (large, consumed by export/derive-cap)
```

Key mechanics:

- **Byte-offset incremental parsing.** Per file we track `(mtime, size, offset)`.
  On event, seek to last offset and parse only new lines. Partial trailing
  lines rewind the offset so the next event re-reads them.
- **Debounced writes.** Summary: ≥1s between writes. Cache: ≥30s. The cache
  is much bigger and only read periodically, so we amortize disk cost.
- **Atomic writes.** Every write is temp-file + `os.replace`. Readers never
  observe a half-written file. Orphaned `.tmp` files (from a crash mid-write)
  are swept on the next boot.
- **Midnight rollover.** `Aggregates` tracks `today_start`. A periodic check
  detects the local-day boundary and rebuilds the `today` bucket from the
  in-memory request cache (no reparse).
- **External config reload.** `token-scan-overrides.json` and
  `session-accounts.json` are re-read periodically. If they change, the
  aggregate is rebuilt from cached requests (again, no reparse).

## File layouts

### Cache: `~/.claude/token-scan-cache.json`

```json
{
  "timestamp": 1714000000,
  "scan_duration_s": 1.2,
  "challenge_start": "2026-03-23T00:00:00Z",
  "global":    { "work_tokens": ..., "personal_tokens": ..., "by_payer": {...}, ... },
  "today":     { ... },
  "challenge": { ... },
  "files": {
    "/Users/.../session.jsonl": {
      "mtime": 1714000000,
      "size":  123456,
      "offset": 123456,
      "acct": "work",
      "requests": [[rid, ts, inp, out, cache_read, cache_create], ...]
    }
  }
}
```

New fields vs. pre-daemon cache: `size`, `offset`. Old caches (without these
fields) trigger a full reparse once, then self-heal.

### Summary: `~/.claude/token-scan-summary.json`

```json
{
  "timestamp": 1714000000,
  "scan_duration_s": 1.2,
  "global":    {...},
  "today":     {...},
  "challenge": {...},
  "bounty":    { "target": 40000000, "current_work_tokens": ..., "eta_hours": ..., ... },
  "redactions": { "sessions": 68, "ranges": 96 }
}
```

Read by `statusline.sh` every render. Schema stable; adding fields is safe,
removing or renaming requires a bump.

### Durable ledger: `~/.claude/usage-ledger.json`

Written by `bin/usage-ledger.py`. The cache above follows the live transcript
set — a session file deleted by Claude Code's retention drops out of it. The
ledger is the layer that doesn't: per-(local day, model) token sums, deduped
by message id, merged monotonically (a row is only added or raised, never
removed), so usage history survives transcript cleanup and cache rebuilds.
Self-throttled to one scan per `USAGE_LEDGER_INTERVAL_H` hours (default 6),
so it can chain after `scan-tokens.py` in the 60s launchd poll for free.

```json
{
  "version": 1,
  "updated_at": "2026-06-09T20:00:00+00:00",
  "days": {
    "2026-06-08": {
      "claude-opus-4-7": {"input": ..., "output": ..., "cache_write": ...,
                           "cache_write_1h": ..., "cache_read": ..., "messages": ...}
    }
  }
}
```

### Pacing ledger: `~/.accounts/pacing.json`

Written by `accounts.pacing_today()` on a machine with `ACCOUNTS_PACED`, at every
`accounts poll` and every router check, under `pacing.lock`, and replaced whole.
It holds one local day: each paced account's weekly windows read that day, with
when counting began (`from`), the weekly use then (`start_pct`), the highest use
read since (`last_pct`), the window's reset, and the account's own `share` of
the day, in points of weekly allowance.

```json
{
  "version": 1,
  "day": "2026-11-18",
  "accounts": {
    "acme-team-2": [
      {"from": 1795046400, "start_pct": 65.0, "last_pct": 80.0,
       "resets_at": 1795114740, "share": 35.0}
    ]
  }
}
```

An account's burn is the sum of its windows' `last_pct − start_pct`; it takes new
work while that is short of its share, a Codex account while it is short of the
part of its share due by three hours from now. The budget `accounts status` prints is the
sum of the shares.
A ledger from another day starts over; a window whose reset passed and whose next
reading names a later one gets a second window from that reset, at 0%. The
snapshot carries the result as `pacing` (`patterns`, `budget`, `burned`, `closed`,
`draining`, `runs_to_wall`, `shares` with each account's `burned` and `share`,
`fallback`, `since`, `until`, `problem`, `takes_work`), which the account boards render and
`bin/remote_jobs.py` reads for when a paced account takes work again; with
`ACCOUNTS_PACED` unset there is no `pacing` key and no ledger.

## Remote boards

`accounts poll` publishes this machine's board to
`~/.accounts/statusline-snapshot.json` (and `codex-accounts poll` to
`~/.codex-accounts/usage.json`). A machine configured with
`REMOTE_ACCOUNT_BOARDS` copies those same two files from each named board:

```
board machine                          this machine
  accounts poll ────► snapshot.json        accounts poll
  codex-accounts poll ► usage.json    ──ssh──► ~/.accounts/remote/<name>/
  jobs-publish ─────► handoffs/jobs.json           statusline-snapshot.json
                                                 codex-usage.json
                                                 jobs.json
                                                 meta.json  (fetched_at, error, up)
                                                      │
                                               statusline.sh / codex_statusline.py
```

`bin/remote_boards.py` owns the pull. Properties the renderers depend on:

- The pull happens on the poll, never on a render — no renderer opens a socket.
- Exactly the three files above are read from a board, and every document is
  scrubbed of token-shaped keys before it is written.
- `meta.json` carries `fetched_at` (last *success*), the last `error`, and the
  up-check verdict (`up`: true, false or null; `probe: "auth"` when the check's
  own login expired), so a stale or failed pull keeps the previous numbers and
  states its age instead of rendering zeros.
- Only a board whose up-check exits 1 is not contacted at all; any other
  failure of the check leaves the pull as the probe.
- A board with a running job is pulled every 30s instead of the configured
  interval, so a job's progress is not a minute stale.

## Unattended jobs

`bin/remote_jobs.py` (installed as `jobs-publish`, on a 30s timer) rewrites
`~/handoffs/jobs.json` on the machine running the jobs. A job is one tmux
session working out of `~/handoffs/<slug>/`, which holds the `job.json` written
when it was sent and the `report.md` it writes when it finishes.

Every field is derived from what is observable on that machine, never from the
session cooperating; the one read from off it is each lane PR's state on GitHub:

| field | derived from |
|---|---|
| `state` | while a read it depends on fails, the last publish's (see below); otherwise `report.md` first, the word of its first `status:` line when that is `done`, `blocked`, `paused` (its owner told the lane to wait) or `stopped` (what `handoff.sh stop` writes), else the tmux session and the router or Codex process under its panes (both → running; no session in a `tmux list-panes` that answered, or that said no server runs → gone; the session without either → gone, or waiting for a stacked lane or for a lane whose launcher is between runs, paused at the quota wall or short of one); either `gone` reads `starting` instead while the job is under `LAUNCH_WINDOW_S` (300s) past its `sent_at` and no earlier publish listed a tmux session for that send, since the sender writes `job.json` before it starts the session; `held` and `queued` come from the router state and the lane queue; a running job whose pane the pane reader agent-workflows installs (`~/handoffs/lane-pane.sh state <session>`) sees at a permission dialog or a start-up question, or whose live Claude shows it a screen it has not named since `unread_since`, `UNREAD_SCREEN_S` (120s) ago → prompt, and with no reader installed the state is unchanged |
| `unread_since` | when a live Claude's pane first showed the screen the pane reader still cannot name, kept through a failed read; 0 while it can |
| `started` | the `sent_at` of the send a publish has listed the job's tmux session for, kept from publish to publish; 0 until one has, so a lane sent again under its slug starts over |
| `stale_since`, `reads_failed` | 0 and `[]` when every read the row needs answered; see below |
| `quota` | the launcher's `quota-wait.json` (`since`, `next_poll`, and `walled`, the `claude` and `codex` it names, none until the launcher finds a wall), counted only while it is no more than 120s past its next poll and its pid is a process started before the file's last write, under one of the job's panes; `resumes_at` is when the first account in a walled pool frees, by this machine's own `~/.accounts/statusline-snapshot.json` and `~/.codex-accounts/usage.json` and each router's own pick rules: Claude walls at `accounts.HARD_WALL_PCT` on either window, with a polled null 5-hour window read as 0 and expired, canceled and stale rows skipped, and a paced account no earlier than the snapshot's `pacing.until` while its `pacing.shares` burn has reached its share, unless it is draining, the pool has fallen back, or pacing has a problem (a snapshot with no `shares` falls back to `pacing.closed`); Codex walls at 100% on either window, with errored, stale and flagged rows skipped (0 when they name no reset ahead); `{}` on every other job |
| `head` | `git rev-parse --short HEAD` in the job's worktree |
| `branch` | The branch the job's worktree is on, so a renamed one is current; `job.json`'s when HEAD is detached or the worktree is gone |
| `unpushed` | `git rev-list --count HEAD --not --remotes` in the job's worktree, also excluding every commit the reflog of `origin/<branch>` names, and the reflog of `<branch>` itself while it matches `origin/<branch>`, for the branch the worktree is on and the one `job.json` names: commits no remote-tracking ref holds or held. A worktree left on a lane's pre-squash or pre-rebase commits, which the PR's pushed head has replaced, reads 0 |
| `updated_at` | the newest mtime in the job's dir and its session's workflow journals, leaving out what the lane did not write: what `handoff.sh` writes on send, adopt and `stop --keep` (`brief.md`, `job.json`, `launch.sh` and the scripts it installs beside them, `keep`) and what agent-workflows' lane-retire sweep writes (`pr.json`, `reaped.md`, `retired.txt`) |
| `account`, `handoffs` | the live router state file whose pid descends from a pane of the job's tmux session; with none, `account` is `<label>-codex`, as the account rows name it, for the `CODEX_ROUTED_LABEL` in the environment of the oldest Codex process under those panes, or of the one that outlived them in the job's worktree |
| `handoffs_last_hour` | the same file's `handoff_times`, the times of the router's last 20 moves, which the router seeds and every render of the status line carries forward: the moves in the last hour when there are more than 2, else 0 |
| `pr` | the lane's newest PR, as agent-workflows' lane-retire timer names it in the job's `pr.json` (`number`, `url`), then GitHub's state of it now: one GraphQL query per publish reads every lane PR. `verdict` is the emoji opening the review bot's newest review, or comment, on the PR's head commit (a review names its commit, a comment carries it in its body); `verdict_stale` is true when the bot's verdicts are all on older heads; `conflicts` is GitHub's `mergeable` reading `CONFLICTING` against the PR's base, and while GitHub reads `UNKNOWN`, recomputing after the base moved, what the last publish said of the same PR; `checked_at` is the read's time. When the read fails, the row keeps `pr.json`'s number, state, url and `checked_at`, with no verdict |
| `workflows` | the Workflow journals under that session's project directory |
| `messages` | the last 20 lines of the job's `outbox.jsonl`, which the lane appends with `handoff.sh notify` |

`messages` carries every recent line, read or not: which ones a session has seen is known only
on the machine that reads them. There, `handoff.sh wait` and the `photon-jobs-notify` hook deliver
each id once and leave a marker at `~/.local/state/photon-jobs/read/<id>`, and both renderers
count a job's messages with no marker as unread on its row. An id that is not a plain name is
dropped, and control characters in the text become spaces, so a line from the box never names a
path or drives a terminal here.

A workflow counts as **running** when agents it started have no `result` or
`failed` line *and* the job itself is still running or at a prompt. Journal lines carry no
timestamps and an agent can work for an hour without writing one, so mtime
cannot tell working apart from killed; the owning session's liveness can.
`started_at` is the mtime of the workflow's script, which is written at launch.

The file is replaced with `os.replace`, so a reader sees one version or the
next. An empty `jobs` map is a valid result.

**A read that fails says nothing about what is there.** A command that times out (5s) or cannot
start; a `tmux list-panes` that exits non-zero for any reason but no server running; a `/proc`,
router-state, queue, `quota-wait.json`, `after`, `report.md` or `job.json` read or stat that errors;
a live router's state file or a `quota-wait.json` that does not parse; git exiting non-zero in a
worktree that is still there: each is a failed read, never an empty one. A file that is not there,
and a worktree since removed, are empty reads.

While a read the lane's state depends on fails, the row keeps the last publish's `state`,
`held_until`, `queue_position`, `after`, `quota`, `account`, `handoffs`, `handoffs_last_hour` and
`workflows`; `stale_since` is when the first publish whose read failed ran, and `reads_failed` names
the reads. The kept `state` is `unknown` when no publish had the lane, or when a read that answered
rules it out: a session tmux listed is not `gone`, and a lane with no report is not `done`,
`blocked`, `paused` or `stopped`. A report, or a tmux read that listed no session, still settles the state
whatever else failed, so a failed read never makes a lane `gone`. A git read that failed keeps the
last `head` and `unpushed`, named in `reads_failed`, without making the state stale. A lane whose
`job.json` cannot be read keeps its whole last row.

The board's own `reads_failed` names the machine-wide reads that failed: `github`, `tmux`,
`processes`, `routers`, `queue`, and `handoffs` when the lanes' directory cannot be listed, in which
case every lane keeps its last row. A publish reads GitHub first, then the machine, and starts no
command past 20 seconds in, so on a saturated box it still ends inside its 30s period; every read
it did not get to is a failed one.

The query costs one point of the GitHub login's 5,000-an-hour GraphQL budget whatever the
number of lane PRs, so the 30s timer spends 120 an hour while any lane has a PR,
and none while none does.

## Lane ownership

`bin/lane_ownership.py` (installed as `lane-own`) owns `~/.accounts/lanes.json`, the
list of what each laptop lane owns, keyed by the lane's session name:

```json
{"version": 1, "lanes": {"infra": {"prs": ["meetsol/iris#8824"], "tickets": ["IRI-12283"], "photon": ["gate-watch"]}}}
```

PR keys are lower case `owner/repo#number`. Every edit takes `lanes.json.lock` and
replaces the file whole. `accounts poll` calls `refresh_if_due()`, which reads every
listed PR in one `gh api graphql` query, no more than every 90 seconds unless a listed
PR has never been read, and writes `~/.accounts/lane-prs.json`:

```json
{"version": 1, "checked_at": 1794870000, "attempted_at": 1794870000, "error": null,
 "prs": {"meetsol/iris#8824": {"state": "OPEN", "status": "approved"}}}
```

A failed read keeps `prs` and `checked_at` and sets `attempted_at` and `error`. A PR read
as merged or closed is dropped from the list. The status line reads both files and
the session's name (the transcript's last `custom-title` entry, read incrementally
from a byte offset cached in `/tmp/claude/statusline-name-<session>.txt`), and makes
no call of its own.

## Classification precedence

Every request gets two labels:

1. **work-type** — `work | personal | unknown`. Derived (precedence, first match wins):
   1. Manual override entry for the session (optionally with a time range).
   2. Path classifier: cwd/tool-path substring matches against `WORK_PATHS` /
      `PERSONAL_PATHS` from `statusline.conf`.
   3. Content classifier: keyword hits in user prompts (`WORK_KEYWORDS` /
      `PERSONAL_KEYWORDS`), weighted 3× path hits.
   4. Parent-session inheritance (subagent files only).
   5. `unknown`.
2. **payer** — any label in `EMAIL_PAYER_MAP`, else `unknown`. Derived from
   `session-accounts.json` by matching the request timestamp against the
   session's span ranges. Payer is orthogonal to work-type.

## Failure modes

| Scenario                  | Behavior                                                   |
|---------------------------|------------------------------------------------------------|
| Partial trailing line     | Rewinds offset; retries on next event                     |
| File truncated / rotated  | `size < prev.size` → reparse from zero                    |
| Daemon crash mid-write    | Next boot sweeps stale `.tmp` files                       |
| Daemon crash / OOM        | launchd restarts after 10s (ThrottleInterval)             |
| fswatch stops             | stdin EOF → daemon exits → launchd respawns watcher       |
| Clock change / DST        | Midnight check reads local-time boundary each tick        |
| Stale cache schema        | Missing offset field → reparse once, cache heals          |
| File deleted              | Cache entry dropped; in-memory aggregates retain requests |

## Installation

```bash
macos/launchd/install-daemon.sh            # install / reload
macos/launchd/install-daemon.sh --remove   # unload and delete plist
macos/launchd/install-accounts-poll.sh     # account-board poller (1m); --remove to drop
linux/systemd/install-agents.sh            # Linux: the same pollers as user timers
```

`install-account-router.sh` picks the right one by platform. On Linux the timers
are systemd *user* units, so `loginctl enable-linger $USER` is what keeps a board
publishing after logout.

## Testing

```bash
python3 test/test_scan_tokens.py           # unit + e2e
```

The e2e test shells out to both CLIs against a synthetic tempdir and asserts
identical output.
