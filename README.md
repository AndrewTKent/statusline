<h1 align="center">statusline</h1>

<p align="center">
  Status lines, usage tracking and multi-account routing for Claude Code and the Codex CLI.
</p>

<p align="center">
  <a href="https://www.npmjs.com/package/@andrewkent/claude-statusline"><img alt="npm" src="https://img.shields.io/npm/v/@andrewkent/claude-statusline?color=cb3837&logo=npm&label=npm"></a>
  <a href="https://github.com/AndrewTKent/statusline/actions/workflows/ci.yml"><img alt="CI" src="https://github.com/AndrewTKent/statusline/actions/workflows/ci.yml/badge.svg"></a>
  <img alt="platform" src="https://img.shields.io/badge/platform-macOS%20%C2%B7%20Linux%20%C2%B7%20Windows%20%28Git%20Bash%29-blue">
  <a href="LICENSE"><img alt="license" src="https://img.shields.io/badge/license-MIT-green"></a>
</p>

<p align="center">
  <a href="#install">Install</a> &middot;
  <a href="#components">Components</a> &middot;
  <a href="#claude-code-status-line">Claude Code</a> &middot;
  <a href="#codex-status-line">Codex</a> &middot;
  <a href="#accounts">Accounts</a> &middot;
  <a href="#privacy-and-network-use">Privacy</a> &middot;
  <a href="#documentation">Documentation</a>
</p>

---

```
model   Fable 5.ultracode
time    ⏱ 2:29:20
account you@example.com
repo    my-project feature/fix-the-thing (v1.2.0*)
pr      #N Fix The Thing The Session Is Working On
context ●●●●●●●○○○○○○○○ 49%
session ●●●●●●●●●○○○○○○ 60.2%   resets 10:00pm PDT
weekly  ●●●●○○○○○○○○○○○ 31.07%  resets jul 27, 12:00pm PDT
fable   ●●●●○○○○○○○○○○○ 33%
usage   today 5.57M · session 1.16M · lifetime 593.31M
  acct        5h   reset   week   fable   reset
· Work       84%   2h15m    51%     80%      2d
· Work-Max   25%   2h25m    68%    100%      2d
* Personal   60%   3h45m    31%     33%      6d
· Side        0%       —   100%     16%      2d
```

The Claude Code status line shows the model, session time, account, repository, pull request, context fill, rate-limit windows and token totals, one labeled row per fact. It is a single bash script whose only dependency is `jq`. The other components are optional and install separately.

## Install

```bash
curl -fsSL https://raw.githubusercontent.com/AndrewTKent/statusline/main/install.sh | bash
```

Restart Claude Code afterwards. To read the installer before running it, download [`install.sh`](install.sh) and run it locally.

| Method | Command |
|--------|---------|
| npm | `npx @andrewkent/claude-statusline install` |
| Manual | Copy `bin/statusline.sh` to `~/.claude/statusline.sh` and point `statusLine` at it ([steps](docs/statusline.md#install)) |
| Windows | Runs under Git Bash ([steps](docs/statusline.md#windows-git-bash)) |

**Requirements:** [`jq`](https://jqlang.github.io/jq/) and a logged-in Claude Code. [`gh`](https://cli.github.com/) is optional and adds pull request badges.

## Components

Each component reads and writes the same local data files, so they agree with one another and add no extra API calls.

| Component | What it does | Requires | Reference |
|-----------|--------------|----------|-----------|
| [Claude Code status line](#claude-code-status-line) | The dashboard above, in seven formats | `jq` | [docs/statusline.md](docs/statusline.md) |
| [Codex status line](#codex-status-line) | A fixed footer for the Codex CLI, and a live view of every session | Codex CLI, Python 3, `tmux` | [docs/codex.md](docs/codex.md) |
| [Accounts](#accounts) | Routes each session to the subscription account with headroom, and shows a per-account board | Python 3; macOS or Linux | [docs/accounts.md](docs/accounts.md) |
| [Token scanning](#token-scanning) | Attributes every token to work or personal use and to the plan that paid | Python 3 | [docs/token-scanning.md](docs/token-scanning.md) |
| [Agent Metrics](#agent-metrics) | Opt-in local history and dashboard | Python 3.11+ | [docs/agent-metrics.md](docs/agent-metrics.md) |
| [macOS apps](#macos-apps) | Menu bar app, Raycast extension and widget bridge | macOS | [docs/macos.md](docs/macos.md) |

## Claude Code status line

Claude Code pipes a JSON status blob to the script, which prints one row per fact. A row appears only when its data exists. Rate limits refresh in the background, so a render never waits on the network except to validate a changed credential.

### Formats

Set `FORMAT=` in `~/.claude/statusline.conf`, or the `STATUSLINE_FORMAT` environment variable. Details: [docs/formats.md](docs/formats.md).

| Format | What it renders |
|--------|-----------------|
| `default` | The multi-line dashboard above; falls through to `narrow` below `NARROW_THRESHOLD` (60) columns |
| `compact` | Only the `context` and `session` rows |
| `narrow` | The `default` facts with short labels and bars scaled to the width |
| `sigil` | One dense, width-adaptive line, for tmux status bars |
| `sparkline` | `default` plus cost and 5h-rate trend charts over the last 15 sessions |
| `rprompt` | Writes a zsh right-prompt to `~/.claude/rprompt.txt` |
| `iterm2` | Pushes values to the iTerm2 status bar, or the Kitty window title |

### Configuration

`~/.claude/statusline.conf` is sourced by bash, and every setting is optional. The full list is in [docs/configuration.md](docs/configuration.md), with an annotated example at [`config/statusline.conf.example`](config/statusline.conf.example).

| Key | Effect |
|-----|--------|
| `FORMAT` | Render mode (table above) |
| `DAILY_BUDGET` | Daily cost ceiling; adds the `budget` row |
| `ACCOUNT_LABELS`, `LABEL_COLORS` | Email pattern to short account tag, and its color |
| `SHOW_ACCOUNT_RESETS` | Adds the per-account board |
| `SHARED_ACCOUNT_SNAPSHOT` | Read account and quota rows only from the `accounts` snapshot |
| `WORK_PATHS`, `PERSONAL_PATHS`, `WORK_KEYWORDS`, `PERSONAL_KEYWORDS` | Work/personal token classifier |

## Codex status line

`codex-statusline` launches Codex with a fixed bottom pane showing the model, elapsed time, routed account, repository, context, tokens, permissions and each Codex account's weekly quota. `codex-top` is a live view of every parent and subagent session. Both read local state only and call no API.

```bash
./install-codex.sh
codex-statusline
```

**Requirements:** the Codex CLI, Python 3, `~/.local/bin` on `PATH`, and `tmux` for the multi-line footer.

## Accounts

`accounts` routes each Claude Code session to one of several subscription accounts, each in its own native profile under `~/.accounts/profiles/<label>`. `codex-accounts` does the same for Codex. A supervisor resumes a session on another account before a rate-limit window is exhausted. When no safe account is left, the overage guard, on by default, stops the session at 100% of a window, before extra usage starts.

```bash
./install-account-router.sh
accounts status
```

| Command | What it does |
|---------|--------------|
| `accounts status` | Mode and per-account 5-hour, weekly and Fable headroom |
| `accounts auto` | Clear global and pane pins, then route supervised sessions to the freshest account |
| `accounts set <label>` | Force every supervised session onto `<label>` |
| `accounts pane set <label>` | Pin only the current terminal pane |
| `accounts fable` | Switch live supervised sessions to Fable while headroom is available |
| `accounts poll` | Refresh dormant profiles, then poll every routable account |
| `accounts move <label> --to <host>` | Move an account to another machine (`--from <host>` pulls one here) |
| `accounts login --box <host> <label>` | Log another machine in to `<label>`; the browser step runs here and no credential leaves either machine |

Three behaviors are worth knowing before you rely on it:

- **A login lives on one machine.** Claude's OAuth refresh rotates the refresh token, so two machines sharing one login sign each other out. `accounts move` transfers a login and removes it from the source. A second machine that needs the same account gets its own login with `accounts login --box`.
- **Pins can be turned off per machine.** `ACCOUNTS_PINS=0` in `~/.claude/statusline.conf` makes `accounts set` and `accounts pane set` refuse and ignores stored pins, so every launch and handoff goes to the account with headroom. This suits a machine that runs unattended sessions.
- **Named sessions show what they own.** A session started with `claude --name infra`, or renamed with `/rename infra`, shows its open pull requests on one row, most pressing first. `lane-own give infra acme/app#123 ENG-456` assigns items to it.

The full command list, Codex setup, quota pacing, remote boards and unattended jobs are in [docs/accounts.md](docs/accounts.md).

## Token scanning

`bin/scan-tokens.py` scans every session transcript in the background, attributes each request to work or personal use and to the plan that paid, and feeds the `tokens` and `usage` rows. `bin/usage-ledger.py` keeps a per-day, per-model ledger at `~/.claude/usage-ledger.json` that survives transcript cleanup.

Reference: [docs/token-scanning.md](docs/token-scanning.md). Engine design: [`bin/ARCHITECTURE.md`](bin/ARCHITECTURE.md).

## Agent Metrics

Local history and a dashboard for Claude Code and Codex. It is opt-in: neither installer starts it, and nothing is collected until you run one of its commands.

```bash
bin/agent-metrics init
bin/agent-metrics sync --max-lines 5000
bin/agent-metrics serve
```

Requires Python 3.11 or newer. Reference: [docs/agent-metrics.md](docs/agent-metrics.md).

## macOS apps

A menu bar app, a Raycast extension and a widget bridge read the files the status line already writes. Reference: [docs/macos.md](docs/macos.md).

## Privacy and network use

Everything runs on your machine, and the project operates no server.

- **Local files.** The tools read Claude Code's status blob, your session transcripts and your local credentials, and write caches and ledgers in your home directory. The status line's are listed in its [file table](docs/statusline.md#files).
- **Network requests.** The Claude Code status line asks Anthropic's API for the logged-in account's usage and profile, and asks GitHub for pull request status through `gh`. The Codex tools call no API. `accounts move`, `accounts login --box` and remote boards connect over SSH to machines you name.
- **Agent Metrics.** It stores numerical metadata and opaque IDs, never prompts, transcript text, credentials or emails, and its dashboard binds to loopback only.

## How it works

On each render the script parses the status blob with one `jq` call, resolves the account, updates the daily ledgers, reads the token-scan summary, builds the git and pull request segment from caches, and renders. Network refreshes run in the background.

The step-by-step pipeline, cache lifetimes and file list are in [docs/statusline.md](docs/statusline.md#how-it-works). The token-scan engine, remote boards and unattended jobs are in [`bin/ARCHITECTURE.md`](bin/ARCHITECTURE.md).

## Documentation

| Document | Covers |
|----------|--------|
| [docs/statusline.md](docs/statusline.md) | Install, every row, pull request badges, the render pipeline, files written |
| [docs/formats.md](docs/formats.md) | Each render format |
| [docs/configuration.md](docs/configuration.md) | Every setting |
| [docs/codex.md](docs/codex.md) | The Codex footer, scrolling, native mode, permissions |
| [docs/accounts.md](docs/accounts.md) | Account routing, quota limits, pacing, remote boards, unattended jobs |
| [docs/token-scanning.md](docs/token-scanning.md) | The token scanner, overrides and the durable ledger |
| [docs/agent-metrics.md](docs/agent-metrics.md) | Agent Metrics commands, dashboard and privacy |
| [docs/macos.md](docs/macos.md) | The macOS apps |
| [`bin/ARCHITECTURE.md`](bin/ARCHITECTURE.md) | Internal design and file layouts |

## Uninstall

```bash
# curl install
curl -fsSL https://raw.githubusercontent.com/AndrewTKent/statusline/main/uninstall.sh | bash

# npm install
npx @andrewkent/claude-statusline uninstall

# Codex status line
./uninstall-codex.sh
```

For a manual install, delete `~/.claude/statusline.sh` and remove the `statusLine` key from `~/.claude/settings.json`. For Codex, optionally also `rm ~/.codex/statusline.conf`.

## Contributing

Issues and pull requests are welcome. CI runs ShellCheck over the shell scripts and the suites under [`test/`](test); the exact commands are in [`.github/workflows/ci.yml`](.github/workflows/ci.yml).

## License

[MIT](LICENSE). This is an independent project and is not affiliated with Anthropic or OpenAI.
