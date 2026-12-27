"""Codex is never used past its week: the guard refuses starts and the watcher ends runs.

Every Codex here is a stand-in and every reading is simulated; nothing calls a model.
"""

import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

BIN = Path(__file__).resolve().parents[1] / "bin"
sys.path.insert(0, str(BIN))

import codex_guard as guard  # noqa: E402

accounts = guard.codex_accounts
WEEK = accounts.WEEK_MINUTES
# The npm package's launcher: it answers a quota poll from a file, and otherwise says how it was run.
LAUNCHER = """#!/usr/bin/env python3
import json, os, sys
if "app-server" not in sys.argv or not os.path.exists(os.environ["STUB_READING"]):
    print("RAN", *sys.argv[1:])
    raise SystemExit(0)
for line in sys.stdin:
    request = json.loads(line)
    if request.get("id") == 0:
        print(json.dumps({"id": 0, "result": {}}), flush=True)
    if request.get("id") == 1:
        print(json.dumps({"id": 1, "result": json.load(open(os.environ["STUB_READING"]))}), flush=True)
"""


class Box:
    def __init__(self, root: Path):
        self.root = root
        self.home = root / "accounts/profiles/team"
        self.shared = root / "codex-home"
        self.command = root / "npm/bin/codex"
        self.package = root / "npm/lib/node_modules/@openai/codex/bin/codex.js"
        self.server = root / "server.json"
        self.usage = root / "accounts/usage.json"
        self.lane = root / "handoffs/a-lane"
        self.worktree = root / "worktree"
        self.native = root / f"stub{os.getpid()}"
        for folder in (self.home, self.shared / "sessions", self.command.parent, self.package.parent, self.lane, self.worktree):
            folder.mkdir(parents=True)
        self.package.write_text(LAUNCHER)
        self.package.chmod(0o755)
        self.command.symlink_to(BIN / "codex_guard.py")
        (self.home / "auth.json").write_text(json.dumps({"tokens": {"account_id": "acct"}}))
        registry = {"accounts": {"team": {"home": str(self.home), "account_id": "acct"}}}
        (root / "accounts/accounts.json").write_text(json.dumps(registry))
        (self.lane / "job.json").write_text("{}")
        self.env = {
            **{key: value for key, value in os.environ.items() if key != "CODEX_REAL_BIN"},
            "CODEX_ACCOUNTS_HOME": str(root / "accounts"),
            "CODEX_SHARED_HOME": str(self.shared),
            "CODEX_GUARD_BIN": str(self.command),
            "CODEX_HOME": str(self.home),
            "PHOTON_HANDOFF_DIR": str(self.lane),
            "STUB_READING": str(self.server),
            "STATUSLINE_TZ": "America/Los_Angeles",
        }

    def npm_link(self) -> None:
        self.command.unlink(missing_ok=True)
        self.command.symlink_to(os.path.relpath(self.package, self.command.parent))

    def board(self, used: float, age: float = 0, resets_in: float = 86400) -> None:
        window = {"used_percent": used, "window_duration_mins": WEEK, "resets_at": time.time() + resets_in}
        self.usage.write_text(json.dumps({"team": {"fetched_at": time.time() - age, "rate_limits": {"primary": window}}}))

    def serve(self, used: float, resets_in: float = 86400) -> None:
        window = {"usedPercent": used, "windowDurationMins": WEEK, "resetsAt": time.time() + resets_in}
        self.server.write_text(json.dumps({"rateLimits": {"primary": window}}))

    def stream(self, used: float, account: str = "acct", resets_in: float = 86400) -> None:
        day = self.shared / "sessions/2026/12/26"
        day.mkdir(parents=True, exist_ok=True)
        window = {"used_percent": used, "window_minutes": WEEK, "resets_at": time.time() + resets_in}
        limits = {"limit_id": "codex", "primary": window, "secondary": None}
        lines = [
            {"type": "session_meta", "payload": {"creator_account_id": account}},
            {
                "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + 1)),
                "payload": {"type": "token_count", "rate_limits": limits},
            },
        ]
        (day / f"rollout-{account}.jsonl").write_text("".join(json.dumps(line) + "\n" for line in lines))

    def codex(self, *args: str, **env: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            [self.command, *args], env={**self.env, **env}, capture_output=True, text=True, timeout=60, check=False
        )


@pytest.fixture
def box(tmp_path):
    return Box(tmp_path)


@pytest.mark.parametrize("used", [99, 100])
def test_a_start_past_the_week_is_refused_with_its_reset(box, used):
    box.board(used, resets_in=86400)
    result = box.codex("exec", "fix it")
    assert (result.returncode, result.stdout) == (guard.REFUSED, "")
    reset = subprocess.run(["date", "-d", "+1 day", "+%b %-d"], env={**os.environ, "TZ": "America/Los_Angeles"}, capture_output=True, text=True, check=True)
    assert f"team's week reads {used}% used" in result.stderr and reset.stdout.strip() in result.stderr


def test_a_start_with_week_left_runs_as_it_was_asked(box):
    box.board(98)
    assert box.codex("exec", "-m", "x", "fix it").stdout == "RAN exec -m x fix it\n"


@pytest.mark.parametrize(
    "args", [["login"], ["--version"], ["mcp", "list"], ["-c", "a=b", "features"], ["exec", "--help"]], ids=" ".join
)
def test_a_command_that_calls_no_model_still_runs(box, args):
    box.board(100)
    assert box.codex(*args).stdout == f"RAN {' '.join(args)}\n"


@pytest.mark.parametrize(
    "args",
    [[], ["login to the site"], ["-m", "login", "hi"], ["review"], ["resume", "--last"], ["app-server"], ["mcp-server"], ["exec", "--", "--help"]],
    ids=" ".join,
)
def test_anything_that_can_call_the_model_is_refused(box, args):
    box.board(100)
    assert box.codex(*args).returncode == guard.REFUSED


def test_an_unreadable_week_starts_nothing(box):
    box.board(40, age=90)
    result = box.codex("exec", "fix it")
    assert result.returncode == guard.REFUSED and "could not be read" in result.stderr


def test_a_home_no_account_owns_starts_nothing(box):
    box.board(10)
    assert box.codex("exec", "hi", CODEX_HOME=str(box.shared)).returncode == guard.REFUSED


def test_an_old_reading_is_taken_again_before_a_start(box):
    box.board(40, age=90)
    box.serve(100)
    assert "reads 100% used" in box.codex("exec", "fix it").stderr


def test_a_start_works_again_after_the_reset(box):
    box.board(100, age=30, resets_in=-10)
    box.serve(1, resets_in=7 * 86400)
    assert box.codex("exec", "fix it").stdout == "RAN exec fix it\n"


def test_a_running_sessions_stream_counts_when_it_is_fresher(box):
    box.board(97)
    box.stream(5, account="another")
    box.stream(100)
    assert "reads 100% used" in box.codex("exec", "fix it").stderr


def test_a_stream_behind_the_board_does_not_reopen_the_week(box):
    box.board(99)
    box.stream(98)
    assert "reads 99% used" in box.codex("exec", "fix it").stderr


def test_a_stream_of_another_accounts_week_is_not_this_ones(box):
    box.board(50)
    box.stream(100, resets_in=3 * 86400)
    assert box.codex("exec", "fix it").returncode == 0


def test_a_poll_that_reaches_the_guard_does_not_poll_again(box):
    box.board(40, age=90)
    result = box.codex("app-server", CODEX_ACCOUNTS_POLLING="1")
    assert result.returncode == guard.REFUSED and "a usage poll reached the guard" in result.stderr


@pytest.fixture
def watched(box, monkeypatch):
    """The watcher in this process, on stand-in runs under a name the box's own watcher does not look for."""
    monkeypatch.setattr(guard, "NATIVE_NAME", box.native.name)
    monkeypatch.setattr(guard, "TERM_WAIT_S", 1.0)
    monkeypatch.setattr(accounts, "NPM_BIN", box.command)
    monkeypatch.setattr(accounts, "PACKAGE_LAUNCHER", box.package)
    monkeypatch.setattr(accounts, "REGISTRY_PATH", box.root / "accounts/accounts.json")
    monkeypatch.setattr(accounts, "USAGE_PATH", box.usage)
    monkeypatch.setattr(accounts, "LOCK_PATH", box.root / "accounts/accounts.lock")
    monkeypatch.setattr(accounts, "ROOT", box.root / "accounts")
    for name in ("CODEX_SHARED_HOME", "STUB_READING", "STATUSLINE_TZ"):
        monkeypatch.setenv(name, box.env[name])
    monkeypatch.delenv("CODEX_REAL_BIN", raising=False)
    shutil.copy(shutil.which("bash"), box.native)
    # bash runs the file its first argument names, so each command is a script of that name.
    (box.worktree / "exec").write_text('sleep 300 & if [ -n "$2" ]; then "$2" exec seat & fi; wait\n')
    (box.worktree / "stubborn").write_text("trap '' TERM\nwhile :; do sleep 0.1; done\n")
    (box.worktree / "login").write_text("sleep 300 & wait\n")
    (box.worktree / "app-server").write_text("sleep 300 & wait\n")
    started = []

    def start(*args: str) -> subprocess.Popen:
        started.append(subprocess.Popen([box.native, *args], cwd=box.worktree, env=box.env, start_new_session=True))
        return started[-1]

    yield start
    for process in started:
        subprocess.run(["pkill", "-KILL", "-s", str(process.pid)], check=False)
        process.wait()


def runs_reach(count: int) -> None:
    deadline = time.monotonic() + 20
    while len(guard.running()) != count and time.monotonic() < deadline:
        time.sleep(0.05)
    assert len(guard.running()) == count


def test_a_spent_week_ends_the_pass_and_its_seats_and_tells_the_lane(box, watched):
    (box.worktree / "work.txt").write_text("uncommitted")
    (box.lane / "progress.md").write_text("# Progress\n")
    box.board(50)
    lane_pass = watched("exec", "brief", str(box.native))
    runs_reach(2)
    guard.tick()
    assert lane_pass.poll() is None

    box.board(100)
    guard.tick()

    assert lane_pass.wait(timeout=5) != 0
    runs_reach(0)
    progress = (box.lane / "progress.md").read_text()
    assert progress.startswith("# Progress\n") and "2 Codex runs were ended from outside: team's week reads 100%" in progress
    assert "sleep 300" in progress
    assert "week reads 100%" in (box.lane / "codex-ended").read_text()
    assert (box.worktree / "work.txt").read_text() == "uncommitted"


def test_a_run_that_ignores_the_signal_is_killed(box, watched):
    box.board(100)
    lane_pass = watched("stubborn")
    runs_reach(1)
    time.sleep(0.3)
    guard.tick()
    assert lane_pass.wait(timeout=5) == -9


def test_what_calls_no_model_and_the_poll_itself_are_left_running(box, watched):
    box.board(100)
    kept = [watched("login"), watched("app-server")]
    time.sleep(0.5)
    guard.tick()
    assert [process.poll() for process in kept] == [None, None]


def test_an_app_server_that_outlives_a_poll_is_ended(box, watched, monkeypatch):
    monkeypatch.setattr(guard, "APP_SERVER_GRACE_S", 0.0)
    box.board(100)
    server = watched("app-server")
    runs_reach(1)
    guard.tick()
    assert server.wait(timeout=5) != 0


def test_the_watcher_reads_an_old_week_again(box, watched):
    box.board(50, age=40)
    box.serve(100)
    lane_pass = watched("exec", "brief")
    runs_reach(1)
    guard.tick()
    assert lane_pass.wait(timeout=5) != 0


@pytest.mark.parametrize("step", ["install", "read_again", "note_lane", "account_label"])
def test_a_step_that_fails_keeps_no_run_alive(box, watched, monkeypatch, step):
    def fail(*_):
        raise RuntimeError("no space left on device")

    monkeypatch.setattr(guard, step, fail)
    monkeypatch.setattr(guard, "UNREAD_MAX_S", 0.0)
    box.board(100, age=40)
    lane_pass = watched("exec", "brief")
    runs_reach(1)
    guard.tick()
    assert lane_pass.wait(timeout=5) != 0


NOW = 1_800_000_000.0


@pytest.mark.parametrize(
    "used,unread_s,resets_in,ends",
    [
        (50, 290, 86400, False),
        (50, 310, 86400, True),
        (97, 100, 86400, False),
        (97, 130, 86400, True),
        (100, 290, -200, False),
        (100, 400, -310, True),
    ],
    ids=["one-failed-read", "unread-too-long", "near-the-end", "unread-near-the-end", "reset-passed", "unread-since-reset"],
)
def test_how_long_a_run_goes_on_unread(used, unread_s, resets_in, ends):
    reading = guard.Reading(used, NOW - unread_s, NOW + resets_in)
    assert (guard.end_reason("team", reading, NOW - 9999, NOW) is not None) is ends


@pytest.mark.parametrize("age,ends", [(290, False), (310, True)])
def test_a_run_never_read_ends_in_minutes(age, ends):
    assert (guard.end_reason(None, None, NOW - age, NOW) is not None) is ends


def test_the_watcher_puts_the_guard_back_after_an_npm_install(box, watched):
    box.npm_link()
    guard.tick()
    assert box.command.resolve() == BIN / "codex_guard.py"


def test_remove_restores_the_npm_command(box, watched):
    guard.remove()
    assert box.command.resolve() == box.package


def test_behind_names_the_codex_the_guard_stands_for(box):
    named = subprocess.run([sys.executable, BIN / "codex_guard.py", "behind"], env=box.env, capture_output=True, text=True, check=False)
    assert named.stdout.strip() == str(box.package)


def test_a_poll_reads_a_spent_account_past_the_guard(box):
    box.board(100)
    box.serve(100)
    polled = subprocess.run([sys.executable, BIN / "codex_accounts.py", "poll"], env=box.env, capture_output=True, text=True, check=False)
    assert polled.stdout == "team: 100% used\n"
