#!/usr/bin/env python3
"""Codex is never used past its week: every start is checked here, and one watcher ends what is running.

Installed as the npm `codex` command, so every caller passes through it: a lane's pass, a nested `codex exec`, a
review seat, an interactive session. Run as `codex-guard` it installs itself, watches, or prints its state.
"""

from __future__ import annotations

import importlib
import json
import os
import signal
import sys
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

import codex_accounts

PROC = Path("/proc")
NATIVE_NAME = "codex"
# Commands that call no model. Anything else may, app-server and mcp-server included.
NO_MODEL_COMMANDS = {
    "apply",
    "archive",
    "completion",
    "debug",
    "delete",
    "doctor",
    "exec-server",
    "features",
    "help",
    "login",
    "logout",
    "mcp",
    "migrate-nfs-db",
    "migrate-rollouts",
    "plugin",
    "sandbox",
    "unarchive",
    "update",
}
INFO_FLAGS = {"-h", "--help", "-V", "--version"}
REFUSED = 75
START_MAX_AGE_S = 60.0
# Short, since a copy of Codex run from an npx cache never passes the guard and only the watcher sees it.
WATCH_INTERVAL_S = 2.0
WATCH_MAX_AGE_S = 30.0
# A run goes on through a gap in readings for a minute per point left, and never past this.
UNREAD_MAX_S = 300.0
# The quota poll is itself an app-server, over within this.
APP_SERVER_GRACE_S = 40.0
TERM_WAIT_S = 5.0
# Readings of one week name its reset a second or so apart.
SAME_RESET_S = 120.0
SESSION_DAYS = 3
SESSION_TAIL_BYTES = 262144
RUNNING_SHOWN = 20


@dataclass(frozen=True)
class Reading:
    used: float
    at: float
    resets_at: float | None

    def void(self, now: float) -> bool:
        """Taken before a reset that has since passed, so it says nothing about the week now."""
        return self.resets_at is not None and self.at < self.resets_at <= now

    def spent(self, now: float) -> bool:
        return self.used >= codex_accounts.WEEK_STOP_PCT and not self.void(now)


@dataclass(frozen=True)
class Run:
    pid: int
    ticks: int
    args: list[str]
    started: float
    env: dict[str, str]


def calls_model(args: list[str]) -> bool:
    options = args[: args.index("--")] if "--" in args else args
    if INFO_FLAGS.intersection(options):
        return False
    word = codex_accounts.first_word(args)
    return word not in NO_MODEL_COMMANDS or (word == "debug" and "app-server" in args)


def account_label(home: str | None, accounts: dict[str, dict[str, str]]) -> str | None:
    path = Path(home or codex_accounts.shared_home()).expanduser().resolve()
    return next((label for label, account in accounts.items() if Path(account["home"]).resolve() == path), None)


def board_reading(row: dict[str, Any]) -> Reading | None:
    kept = codex_accounts.last_good(row)
    used = codex_accounts.week_used(kept or {})
    if kept is None or used is None:
        return None
    resets_at = (codex_accounts.weekly_window(kept) or {}).get("resets_at")
    return Reading(used, float(kept["fetched_at"]), None if resets_at is None else float(resets_at))


def tail_reading(path: Path) -> Reading | None:
    """The newest week a session's own stream carries: every answer reports it."""
    with path.open("rb") as handle:
        handle.seek(max(0, path.stat().st_size - SESSION_TAIL_BYTES))
        lines = handle.read().splitlines()
    for line in reversed(lines):
        if b'"token_count"' not in line:
            continue
        try:
            event = json.loads(line)
            limits = event["payload"]["rate_limits"]
            if limits["limit_id"] != "codex":
                continue
            week = next(
                window
                for window in (limits["primary"], limits["secondary"])
                if window and window["window_minutes"] == codex_accounts.WEEK_MINUTES
            )
            at = datetime.fromisoformat(event["timestamp"].replace("Z", "+00:00")).timestamp()
            return Reading(float(week["used_percent"]), at, float(week["resets_at"]))
        except (KeyError, StopIteration, TypeError, ValueError):
            continue
    return None


def session_account(path: Path) -> str | None:
    with path.open("rb") as handle:
        try:
            return json.loads(handle.readline())["payload"]["creator_account_id"]
        except (KeyError, TypeError, ValueError):
            return None


def stream_readings(account_id: str, now: float) -> list[Reading]:
    days = sorted((codex_accounts.shared_home() / "sessions").glob("*/*/*"))[-SESSION_DAYS:]
    readings = []
    for path in (path for day in days for path in day.glob("*.jsonl")):
        try:
            if now - path.stat().st_mtime > UNREAD_MAX_S or session_account(path) != account_id:
                continue
            reading = tail_reading(path)
        except OSError:
            continue
        if reading is not None:
            readings.append(reading)
    return readings


def newest_reading(label: str, now: float) -> Reading | None:
    """The account's week from the board and from running sessions' streams, as fresh as the newest of them.

    A stream counts only for the board's own week: a session moved between accounts keeps its first one's name. Streams
    report out of order, and a week's use never falls, so the highest figure is the true one."""
    account = codex_accounts.load_registry()[label]
    board = board_reading(codex_accounts.load_usage().get(label, {}))
    if board is None or board.resets_at is None:
        return board
    readings = [board] + [
        stream
        for stream in stream_readings(account.get("account_id", ""), now)
        if abs((stream.resets_at or 0) - board.resets_at) <= SAME_RESET_S
    ]
    return Reading(max(reading.used for reading in readings), max(reading.at for reading in readings), board.resets_at)


def read_again(labels: list[str]) -> None:
    accounts = codex_accounts.load_registry()
    codex_accounts.poll_all({label: accounts[label] for label in labels})


def local_time(epoch: float) -> str:
    zone = importlib.import_module("accounts").pacing_zone()
    return datetime.fromtimestamp(epoch, zone).strftime("%a %b %-d, %-I:%M%p %Z")


def spent_reason(label: str, reading: Reading) -> str:
    opens = f"until it resets {local_time(reading.resets_at)}" if reading.resets_at else "until its reset"
    return f"{label}'s week reads {reading.used:.0f}% used, and Codex is not used past it {opens}, credits included"


def start_refusal(home: str | None) -> str | None:
    """Why a run that can call the model may not start, or None when it may."""
    label = account_label(home, codex_accounts.load_registry())
    if label is None:
        return "this Codex home is not a registered account, so its week cannot be read"
    reading = newest_reading(label, time.time())
    if reading is None or reading.void(time.time()) or time.time() - reading.at > START_MAX_AGE_S:
        read_again([label])
        reading = newest_reading(label, time.time())
    now = time.time()
    if reading is not None and reading.spent(now):
        return spent_reason(label, reading)
    if reading is None or reading.void(now) or now - reading.at > START_MAX_AGE_S:
        return f"{label}'s usage could not be read, and Codex starts only on a fresh reading"
    return None


def end_reason(label: str | None, reading: Reading | None, started: float, now: float) -> str | None:
    """Why a run must end, or None while it may go on."""
    name = label or "its account"
    if reading is None:
        return f"{name}'s usage has never been read" if now - started > UNREAD_MAX_S else None
    if reading.spent(now):
        return spent_reason(name, reading)
    used, since = (0.0, reading.resets_at) if reading.void(now) else (reading.used, reading.at)
    if now - since > min(UNREAD_MAX_S, (codex_accounts.WEEK_STOP_PCT - used) * 60):
        return f"{name}'s usage has not been read for {(now - since) / 60:.0f} min; it last read {reading.used:.0f}%"
    return None


def read_run(proc_dir: Path, boot: float) -> Run | None:
    """The Codex running as this process, when it can call the model."""
    try:
        if proc_dir.stat().st_uid != os.getuid():
            return None
        if os.path.basename(os.readlink(proc_dir / "exe")).removesuffix(" (deleted)") != NATIVE_NAME:
            return None
        argv = (proc_dir / "cmdline").read_bytes().decode(errors="replace").split("\0")[:-1]
        # Codex runs its sandbox and patch helpers as itself under another name.
        if not argv or os.path.basename(argv[0]).startswith("codex-") or not calls_model(argv[1:]):
            return None
        ticks = int((proc_dir / "stat").read_text().rsplit(") ", 1)[1].split()[19])
        started = boot + ticks / os.sysconf("SC_CLK_TCK")
        if codex_accounts.first_word(argv[1:]) == "app-server" and time.time() - started < APP_SERVER_GRACE_S:
            return None
        pairs = (item.partition("=") for item in (proc_dir / "environ").read_bytes().decode(errors="replace").split("\0"))
        return Run(int(proc_dir.name), ticks, argv[1:], started, {key: value for key, _, value in pairs})
    except (OSError, ValueError, IndexError):
        return None


def running() -> list[Run]:
    boot = time.time() - time.clock_gettime(time.CLOCK_BOOTTIME)
    runs = (read_run(path, boot) for path in PROC.iterdir() if path.name.isdigit())
    return [run for run in runs if run is not None]


def commands_under(pids: set[int]) -> list[str]:
    """What the processes had running: the command lines of everything below them that is not Codex."""
    parents, commands = {}, {}
    for path in PROC.iterdir():
        if not path.name.isdigit():
            continue
        try:
            parent = int((path / "stat").read_text().rsplit(") ", 1)[1].split()[1])
            command = (path / "cmdline").read_bytes().decode(errors="replace").replace("\0", " ").strip()
        except (OSError, ValueError, IndexError):
            continue
        parents[int(path.name)], commands[int(path.name)] = parent, command
    below = []
    for pid in sorted(parents):
        ancestor = parents[pid]
        while ancestor in parents and ancestor not in pids:
            ancestor = parents[ancestor]
        program = os.path.basename(commands[pid].partition(" ")[0])
        if ancestor in pids and pid not in pids and commands[pid] and not program.startswith("codex"):
            below.append(f"pid {pid}: {' '.join(commands[pid].split())[:200]}")
    return below


def note_lane(handoff: Path, runs: list[Run], why: str) -> None:
    """Tell the lane before its pass ends: progress.md for the next session, codex-ended for the launcher."""
    if not (handoff / "job.json").is_file():
        return
    commands = commands_under({run.pid for run in runs})
    shown = [f"- {command}" for command in commands[:RUNNING_SHOWN]]
    if len(commands) > RUNNING_SHOWN:
        shown.append(f"- and {len(commands) - RUNNING_SHOWN} more")
    ended = "The Codex pass was" if len(runs) == 1 else f"{len(runs)} Codex runs were"
    listing = "It had running:\n\n" + "\n".join(shown) if shown else "It had no command running."
    with (handoff / "progress.md").open("a") as progress:
        progress.write(
            f"\n## Codex ended, {local_time(time.time())}\n\n{ended} ended from outside: {why}. "
            f"The worktree is as it was left, uncommitted work included. {listing}\n"
        )
    (handoff / "codex-ended").write_text(why + "\n")


def attempt(what: str, step: Callable[..., Any], *args: Any) -> Any:
    """Run one of the watcher's steps. One that fails is logged and never keeps the rest from ending a run."""
    try:
        return step(*args)
    except Exception as exc:
        print(f"could not {what}: {type(exc).__name__}: {exc}", flush=True)
        return None


def signal_runs(runs: list[Run], number: int) -> list[Run]:
    """Signal each run still there, by its start as well as its pid, and return those."""
    alive = {(run.pid, run.ticks) for run in running()}
    left = [run for run in runs if (run.pid, run.ticks) in alive]
    for run in left:
        try:
            os.kill(run.pid, number)
        except ProcessLookupError:
            continue
    return left


def end_runs(runs: list[Run], why: str) -> None:
    lanes: dict[str, list[Run]] = {}
    for run in runs:
        lanes.setdefault(run.env.get("PHOTON_HANDOFF_DIR", ""), []).append(run)
    for handoff, members in lanes.items():
        if handoff:
            attempt("note the lane", note_lane, Path(handoff), members, why)
    signal_runs(runs, signal.SIGTERM)
    deadline = time.monotonic() + TERM_WAIT_S
    while time.monotonic() < deadline and signal_runs(runs, 0):
        time.sleep(0.2)
    signal_runs(runs, signal.SIGKILL)
    print(f"ended {len(runs)} Codex run(s) ({', '.join(str(run.pid) for run in runs)}): {why}", flush=True)


def installed() -> bool:
    return codex_accounts.NPM_BIN.is_symlink() and codex_accounts.NPM_BIN.resolve() == Path(__file__).resolve()


def install() -> bool:
    """Put the guard at the npm command, where an npm install puts its own link back. True when it moved."""
    if installed() or not codex_accounts.PACKAGE_LAUNCHER.is_file():
        return False
    temp = codex_accounts.NPM_BIN.with_name(f".codex-guard.{os.getpid()}")
    temp.unlink(missing_ok=True)
    temp.symlink_to(Path(__file__).resolve())
    os.replace(temp, codex_accounts.NPM_BIN)
    return True


def remove() -> None:
    if installed():
        codex_accounts.NPM_BIN.unlink()
        codex_accounts.NPM_BIN.symlink_to(os.path.relpath(codex_accounts.PACKAGE_LAUNCHER, codex_accounts.NPM_BIN.parent))


def week_now(label: str) -> Reading | None:
    reading = attempt("read the week", newest_reading, label, time.time())
    if reading is None or time.time() - reading.at > WATCH_MAX_AGE_S:
        attempt("poll", read_again, [label])
        reading = attempt("read the week", newest_reading, label, time.time())
    return reading


def tick() -> None:
    if attempt("put the guard back", install):
        print(f"put the guard back at {codex_accounts.NPM_BIN}", flush=True)
    runs = running()
    if not runs:
        return
    accounts = codex_accounts.load_registry()
    by_label: dict[str | None, list[Run]] = {}
    for run in runs:
        label = attempt("name a run's account", account_label, run.env.get("CODEX_HOME"), accounts)
        by_label.setdefault(label, []).append(run)
    for label, members in by_label.items():
        reading = None if label is None else week_now(label)
        due: dict[str, list[Run]] = {}
        for run in members:
            why = end_reason(label, reading, run.started, time.time())
            if why:
                due.setdefault(why, []).append(run)
        for why, ending in due.items():
            end_runs(ending, why)


def watch() -> None:
    while True:
        attempt("check the runs", tick)
        time.sleep(WATCH_INTERVAL_S)


def status() -> int:
    guarded = installed()
    print(f"guard: {'installed at' if guarded else 'MISSING at'} {codex_accounts.NPM_BIN}")
    for label, account in sorted(codex_accounts.load_registry().items()):
        why = start_refusal(account["home"])
        print(f"{label}: {'starts are refused: ' + why if why else 'starts are allowed'}")
    print(f"running: {len(running())} Codex process(es) that can call the model")
    return 0 if guarded else 1


def guard(args: list[str]) -> None:
    if calls_model(args):
        if os.environ.get(codex_accounts.POLLING):
            why = "a usage poll reached the guard instead of the Codex behind it"
        else:
            why = start_refusal(os.environ.get("CODEX_HOME"))
        if why:
            print(f"codex: not started: {why}. Do this work on Claude instead.", file=sys.stderr)
            raise SystemExit(REFUSED)
    target = str(codex_accounts.PACKAGE_LAUNCHER)
    os.execv(target, [target, *args])


def main() -> None:
    if os.path.basename(sys.argv[0]) == "codex":
        guard(sys.argv[1:])
    command = sys.argv[1] if len(sys.argv) == 2 else ""
    if command == "install":
        install()
        raise SystemExit(status())
    if command == "remove":
        remove()
        raise SystemExit(0)
    if command == "status":
        raise SystemExit(status())
    if command == "behind":
        print(codex_accounts.poll_binary())
        raise SystemExit(0)
    if command == "watch":
        watch()
    print("usage: codex-guard install | remove | status | behind | watch", file=sys.stderr)
    raise SystemExit(2)


if __name__ == "__main__":
    main()
