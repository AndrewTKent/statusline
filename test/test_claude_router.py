import contextlib
import importlib.util
import json
import os
import select
import shutil
import signal
import subprocess
import sys
import termios
import time
import tty
import uuid
from datetime import datetime, timezone
from pathlib import Path

import pytest


REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "bin"))
SPEC = importlib.util.spec_from_file_location(
    "claude_router",
    REPO / "bin" / "claude-router.py",
)
assert SPEC and SPEC.loader
claude_router = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(claude_router)
# Kept from before the harness below stubs it.
TRANSCRIPT_PATH = claude_router.session_transcript_path


@pytest.fixture(autouse=True)
def ignore_host_conf(monkeypatch):
    monkeypatch.setattr(claude_router.accounts, "account_stored", lambda _label: True)
    monkeypatch.setenv("ACCOUNTS_HARD_SESSION_LIMIT", "0")
    monkeypatch.setenv("ACCOUNTS_HANDOFF_NOTICE", "0")
    monkeypatch.setenv("ACCOUNTS_HOLD_FOR_RESET", "0")
    monkeypatch.delenv("PHOTON_HANDOFF_DIR", raising=False)
    monkeypatch.setattr(claude_router, "claude_binary", lambda: "/real/claude")


@pytest.mark.parametrize(
    ("session_wall", "fable_wall", "family", "kind"),
    [
        (False, False, "general", None),
        (False, False, "fable", None),
        (True, False, "general", "session"),
        (True, True, "fable", "session"),
        (False, True, "fable", "fable"),
        (False, True, "general", None),
    ],
)
def test_hard_limit_kind_stops_rate_walls_always_and_fable_walls_only_for_fable(
    session_wall,
    fable_wall,
    family,
    kind,
    monkeypatch,
):
    monkeypatch.setattr(
        claude_router.accounts,
        "profile_session_limit_reached",
        lambda label: session_wall,
    )
    monkeypatch.setattr(
        claude_router.accounts,
        "profile_fable_limit_reached",
        lambda label: fable_wall,
    )

    assert claude_router.hard_limit_kind_for("work", family) == kind


# For the fake Claudes that change the mode under a running router: the file is swapped in, as
# `accounts` does, since a router that reads a half-written one migrates it to auto.
_SWAP_MODE = (
    "def swap_mode(text):\n"
    "    changed = home / '.accounts' / 'mode.new'\n"
    "    changed.write_text(text)\n"
    "    changed.replace(home / '.accounts' / 'mode.json')\n"
)


def read_exact(fd, size):
    data = bytearray()
    deadline = time.monotonic() + 1
    while len(data) < size:
        timeout = deadline - time.monotonic()
        assert timeout > 0
        ready, _, _ = select.select([fd], [], [], timeout)
        assert ready
        chunk = os.read(fd, size - len(data))
        assert chunk
        data.extend(chunk)
    return bytes(data)


def test_router_uses_native_binary_when_path_points_to_the_launcher(
    tmp_path, monkeypatch
):
    home = tmp_path / "home"
    native = home / ".local/bin/claude"
    launcher_dir = tmp_path / "launcher"
    native.parent.mkdir(parents=True)
    launcher_dir.mkdir()
    native.write_text("")
    (launcher_dir / "claude").write_text("")
    native.chmod(0o755)
    (launcher_dir / "claude").chmod(0o755)
    monkeypatch.setattr(claude_router.accounts, "HOME", home)
    monkeypatch.setenv("PATH", str(launcher_dir))
    monkeypatch.delenv("CLAUDE_REAL_BIN", raising=False)

    assert claude_router.accounts.native_claude_binary() == str(native)


def test_supervised_launcher_executes_the_router(tmp_path):
    home = tmp_path / "home"
    router = home / ".local/bin/claude-router"
    output = tmp_path / "args.json"
    router.parent.mkdir(parents=True)
    router.write_text(
        "#!/bin/sh\n"
        f"printf '%s\\n' \"$@\" > {output}\n"
    )
    router.chmod(0o755)

    result = subprocess.run(
        [REPO / "shell/claude-supervised", "--resume", "session-id"],
        env={**os.environ, "HOME": str(home)},
        check=False,
    )

    assert result.returncode == 0
    assert output.read_text().splitlines() == ["--resume", "session-id"]


def _launched_rm_prompt_variable(tmp_path, **env):
    home = tmp_path / "home"
    router = home / ".local/bin/claude-router"
    output = tmp_path / "env.txt"
    router.parent.mkdir(parents=True)
    router.write_text(
        "#!/bin/sh\n"
        f"printf '%s' \"${{CLAUDE_CODE_EVEN_MORE_DANGEROUSLY_SKIP_PERMISSIONS-unset}}\" > {output}\n"
    )
    router.chmod(0o755)
    base = {k: v for k, v in os.environ.items() if k != "CLAUDE_CODE_EVEN_MORE_DANGEROUSLY_SKIP_PERMISSIONS"}
    subprocess.run(
        [REPO / "shell/claude-supervised"],
        env={**base, "HOME": str(home), **env},
        check=True,
    )
    return output.read_text()


def test_supervised_launcher_turns_off_the_rm_prompt(tmp_path):
    assert _launched_rm_prompt_variable(tmp_path) == "1"


def test_supervised_launcher_keeps_the_callers_rm_prompt_choice(tmp_path):
    assert _launched_rm_prompt_variable(tmp_path, CLAUDE_CODE_EVEN_MORE_DANGEROUSLY_SKIP_PERMISSIONS="0") == "0"


def _blob(token):
    return json.dumps(
        {
            "claudeAiOauth": {
                "accessToken": token,
                "refreshToken": f"refresh-{token}",
                "expiresAt": 3_000_000_000_000,
                "refreshTokenExpiresAt": 3_000_000_000_000,
            }
        }
    )


def test_new_session_gets_a_stable_session_id():
    args, session_id = claude_router.initial_session_args(
        ["--dangerously-skip-permissions"]
    )

    assert args[-2:] == ["--session-id", session_id]
    assert str(uuid.UUID(session_id)) == session_id


def test_interactive_session_defaults_to_high():
    assert claude_router.with_default_effort(
        ["--dangerously-skip-permissions"]
    ) == [
        "--dangerously-skip-permissions",
        "--effort",
        "high",
    ]


@pytest.mark.parametrize(
    "args",
    [
        ["--effort", "max"],
        ["--effort=ultracode"],
    ],
)
def test_explicit_effort_overrides_the_high_default(args):
    assert claude_router.with_default_effort(args) == args


def test_default_session_name_is_invisible_but_not_trimmed_empty():
    args = claude_router.with_default_session_name(["--resume", "session-id"])

    assert claude_router.option_value(args, "--name") == "\u200b"


def test_legacy_invisible_session_name_is_replaced():
    args = claude_router.with_default_session_name(
        ["--resume", "session-id", "--name", "\u2063"]
    )

    assert claude_router.option_value(args, "--name") == "\u200b"


def test_explicit_session_name_is_preserved():
    args = ["--name", "incident-review"]

    assert claude_router.with_default_session_name(args) == args


def test_explicit_short_session_name_is_preserved():
    args = ["-n", "incident-review"]

    assert claude_router.with_default_session_name(args) == args


def test_handoff_resumes_exact_session_without_reforking():
    session_id = str(uuid.uuid4())

    args = claude_router.resume_session_args(
        [
            "--dangerously-skip-permissions",
            "--resume",
            str(uuid.uuid4()),
            "--fork-session",
            "--model",
            "fable",
        ],
        session_id,
    )

    assert args == [
        "--dangerously-skip-permissions",
        "--model",
        "fable",
        "--resume",
        session_id,
    ]


@pytest.mark.parametrize("selector", ["-r", "--resume", "--from-pr"])
def test_handoff_preserves_flags_after_a_bare_optional_selector(selector):
    session_id = str(uuid.uuid4())
    launch_args = claude_router.with_default_session_name(
        claude_router.with_default_effort([selector])
    )

    args = claude_router.resume_session_args(
        launch_args,
        session_id,
        effort_override="xhigh",
    )

    assert args == [
        "--name",
        "\u200b",
        "--effort",
        "xhigh",
        "--resume",
        session_id,
    ]


@pytest.mark.parametrize(
    ("selector", "value"),
    [
        ("-r", "named-session"),
        ("--resume", "named-session"),
        ("--from-pr", "123"),
    ],
)
def test_handoff_strips_valued_optional_selectors_without_losing_flags(
    selector,
    value,
):
    session_id = str(uuid.uuid4())

    args = claude_router.resume_session_args(
        [
            selector,
            value,
            "--effort",
            "ultracode",
            "--name",
            "incident",
        ],
        session_id,
        effort_override="xhigh",
    )

    assert args == [
        "--name",
        "incident",
        "--effort",
        "xhigh",
        "--resume",
        session_id,
    ]


def test_fable_handoff_can_resume_on_opus():
    session_id = str(uuid.uuid4())

    args = claude_router.resume_session_args(
        ["--model", "fable", "--dangerously-skip-permissions"],
        session_id,
        "opus",
    )

    assert args == [
        "--dangerously-skip-permissions",
        "--model",
        "opus",
        "--resume",
        session_id,
    ]


def test_handoff_replaces_launch_effort_with_live_effort():
    session_id = str(uuid.uuid4())

    args = claude_router.resume_session_args(
        ["--model", "fable", "--effort", "ultracode"],
        session_id,
        "opus",
        "high",
    )

    assert claude_router.option_value(args, "--effort") == "high"
    assert args.count("--effort") == 1


def test_ultracode_launch_clears_legacy_effort_override(monkeypatch, tmp_path):
    monkeypatch.setenv("CLAUDE_CODE_EFFORT_LEVEL", "max")
    selected = {
        "profile": "/profiles/first",
        "label": "first",
        "email": "first@example.com",
        "org_uuid": "org-first",
    }

    env = claude_router.routed_environment(
        selected,
        tmp_path / "router-state.json",
        ["--effort", "ultracode"],
    )

    assert "CLAUDE_CODE_EFFORT_LEVEL" not in env
    assert env["CLAUDE_ROUTER_ULTRACODE"] == "1"


def test_explicit_effort_clears_an_inherited_effort_override(monkeypatch, tmp_path):
    monkeypatch.setenv("CLAUDE_CODE_EFFORT_LEVEL", "max")
    selected = {
        "profile": "/profiles/first",
        "label": "first",
        "email": "first@example.com",
        "org_uuid": "org-first",
    }

    env = claude_router.routed_environment(
        selected,
        tmp_path / "router-state.json",
        ["--effort", "high"],
    )

    assert "CLAUDE_CODE_EFFORT_LEVEL" not in env
    assert "CLAUDE_ROUTER_ULTRACODE" not in env


def test_transcript_cursor_only_accepts_a_new_structured_session_limit(tmp_path):
    transcript = tmp_path / "session.jsonl"
    transcript.write_text(
        json.dumps(
            {
                "type": "user",
                "message": {"content": "You've hit your session limit"},
            }
        )
        + "\n"
    )
    offset = transcript.stat().st_size
    with transcript.open("a") as handle:
        handle.write(
            json.dumps(
                {
                    "type": "assistant",
                    "isApiErrorMessage": True,
                    "apiErrorStatus": 429,
                    "error": "rate_limit",
                    "message": {
                        "content": [
                            {
                                "type": "text",
                                "text": "You've hit your session limit · resets later",
                            }
                        ]
                    },
                }
            )
            + "\n"
        )

    limit_kind, next_offset = claude_router.read_new_session_limit(
        transcript,
        offset,
    )

    assert limit_kind == "session"
    assert next_offset == transcript.stat().st_size


def test_transcript_cursor_distinguishes_a_fable_limit(tmp_path):
    transcript = tmp_path / "session.jsonl"
    transcript.write_text(
        json.dumps(
            {
                "type": "assistant",
                "isApiErrorMessage": True,
                "apiErrorStatus": 429,
                "error": "rate_limit",
                "message": {
                    "content": [
                        {
                            "type": "text",
                            "text": (
                                "You've reached your Fable 5 limit. "
                                "Run /usage-credits to continue or switch models with /model."
                            ),
                        }
                    ]
                },
            }
        )
        + "\n"
    )

    limit_kind, next_offset = claude_router.read_new_session_limit(transcript, 0)

    assert limit_kind == "fable"
    assert next_offset == transcript.stat().st_size


def test_transcript_cursor_does_not_consume_a_partial_record(tmp_path):
    transcript = tmp_path / "session.jsonl"
    partial = b'{"type":"assistant","isApiErrorMessage":true'
    transcript.write_bytes(partial)

    limit_kind, next_offset = claude_router.read_new_session_limit(transcript, 0)

    assert limit_kind is None
    assert next_offset == 0


def test_fable_limit_marks_only_the_fable_window(monkeypatch):
    selected = {
        "email": "work@example.com",
        "org_uuid": "org-work",
    }
    marked = []
    monkeypatch.setattr(
        claude_router.accounts,
        "mark_fable_limit",
        lambda email, org_uuid: marked.append(("fable", email, org_uuid)),
    )
    monkeypatch.setattr(
        claude_router.accounts,
        "mark_session_limit",
        lambda email, org_uuid: marked.append(("session", email, org_uuid)),
    )

    claude_router.mark_detected_limit(selected, "fable")

    assert marked == [("fable", "work@example.com", "org-work")]


def test_fable_limit_can_fallback_to_opus_on_the_same_account(monkeypatch):
    selected = {
        "profile": "/profiles/first",
        "label": "first",
        "email": "first@example.com",
        "org_uuid": "org-first",
    }
    selections = []

    def select_profile(**kwargs):
        selections.append(kwargs)
        if kwargs.get("require_fable"):
            return None
        if kwargs.get("force_label") == "first":
            return selected
        return None

    monkeypatch.setattr(
        claude_router.accounts,
        "select_profile",
        select_profile,
    )
    monkeypatch.setattr(
        claude_router.accounts,
        "profile_general_exhausted",
        lambda _label: False,
    )

    route = claude_router.session_limit_route(
        selected,
        "fable",
        "fable",
        123,
    )

    assert route == (selected, "opus")
    assert selections[0]["avoid_labels"] == {"first"}
    assert selections[0]["require_fable"] is True
    assert selections[1]["avoid_labels"] == {"first"}
    assert selections[1]["require_fable"] is False
    assert selections[2]["force_label"] == "first"


def test_fable_limit_does_not_fallback_to_known_exhausted_general_quota(
    monkeypatch,
):
    selected = {
        "profile": "/profiles/first",
        "label": "first",
        "email": "first@example.com",
        "org_uuid": "org-first",
    }
    selections = []

    def select_profile(**kwargs):
        selections.append(kwargs)
        return selected if kwargs.get("force_label") else None

    monkeypatch.setattr(
        claude_router.accounts,
        "select_profile",
        select_profile,
    )
    monkeypatch.setattr(
        claude_router.accounts,
        "profile_general_exhausted",
        lambda _label: True,
    )

    assert (
        claude_router.session_limit_route(
            selected,
            "fable",
            "fable",
            123,
        )
        is None
    )
    assert not any("force_label" in selection for selection in selections)


def test_generic_session_limit_on_fable_falls_back_to_general(monkeypatch):
    selected = {
        "profile": "/profiles/first",
        "label": "first",
        "email": "first@example.com",
        "org_uuid": "org-first",
    }
    second = {
        "profile": "/profiles/second",
        "label": "second",
        "email": "second@example.com",
        "org_uuid": "org-second",
    }
    selections = []

    def select_profile(**kwargs):
        selections.append(kwargs)
        return None if kwargs.get("require_fable") else second

    monkeypatch.setattr(
        claude_router.accounts,
        "select_profile",
        select_profile,
    )

    route = claude_router.session_limit_route(
        selected,
        "fable",
        "session",
        123,
    )

    assert route == (second, "opus")
    assert selections == [
        {
            "avoid_labels": {"first"},
            "require_fable": True,
            "lease_pid": 123,
            "to_last_resort": True,
        },
        {
            "avoid_labels": {"first"},
            "require_fable": False,
            "prefer_fable": False,
            "lease_pid": 123,
            "to_last_resort": True,
        },
    ]


def test_generic_limit_does_not_restart_the_same_forced_account(monkeypatch):
    selected = {
        "profile": "/profiles/first",
        "label": "first",
        "email": "first@example.com",
        "org_uuid": "org-first",
    }
    monkeypatch.setattr(
        claude_router.accounts,
        "select_profile",
        lambda **_kwargs: selected,
    )

    assert (
        claude_router.session_limit_route(
            selected,
            "fable",
            "session",
            123,
        )
        is None
    )


def test_fable_limit_does_not_reroute_an_opus_session(monkeypatch):
    selected = {
        "profile": "/profiles/first",
        "label": "first",
        "email": "first@example.com",
        "org_uuid": "org-first",
    }
    monkeypatch.setattr(
        claude_router.accounts,
        "select_profile",
        lambda **_kwargs: pytest.fail("spent general quota for a Fable-only limit"),
    )

    assert (
        claude_router.session_limit_route(
            selected,
            "general",
            "fable",
            123,
        )
        is None
    )


@pytest.mark.parametrize(
    "first_child_stays_open",
    [True, False],
    ids=["prompt-remains-open", "child-exits-after-error"],
)
def test_api_session_limit_hands_off_the_same_conversation(
    first_child_stays_open,
    tmp_path,
    monkeypatch,
):
    transcript = tmp_path / "session.jsonl"
    transcript.write_text("")
    first = {
        "profile": "/profiles/first",
        "label": "first",
        "email": "first@example.com",
        "org_uuid": "org-first",
    }
    second = {
        "profile": "/profiles/second",
        "label": "second",
        "email": "second@example.com",
        "org_uuid": "org-second",
    }
    launches = []
    limited = []
    route_families = []
    session_id = str(uuid.uuid4())

    class Child:
        def __init__(self, running):
            self.running = running

        def poll(self):
            return None if self.running else 0

        def wait(self):
            return 0

    def launch(command, **kwargs):
        launches.append((command, kwargs))
        if len(launches) == 1:
            with transcript.open("a") as handle:
                handle.write(
                    json.dumps(
                        {
                            "type": "assistant",
                            "isApiErrorMessage": True,
                            "apiErrorStatus": 429,
                            "error": "rate_limit",
                            "message": {
                                "content": [
                                    {
                                        "type": "text",
                                        "text": (
                                            "You've hit your session limit · "
                                            "resets later"
                                        ),
                                    }
                                ]
                            },
                        }
                    )
                    + "\n"
                )
        return Child(
            running=len(launches) == 1 and first_child_stays_open
        )

    monkeypatch.setattr(
        claude_router,
        "initial_session_args",
        lambda args: ([*args, "--session-id", session_id], session_id),
    )
    monkeypatch.setattr(
        claude_router.accounts,
        "load_mode_snapshot",
        lambda: ({"mode": "auto", "label": None}, (1, 1)),
    )
    monkeypatch.setattr(
        claude_router.accounts,
        "select_profile",
        lambda **kwargs: (second if limited else None)
        if kwargs.get("depart_from")
        else (second if kwargs.get("avoid_labels") else first),
    )
    monkeypatch.setattr(
        claude_router.accounts,
        "mark_session_limit",
        lambda email, org_uuid: limited.append((email, org_uuid)),
    )
    monkeypatch.setattr(
        claude_router,
        "session_limit_route",
        lambda _selected, family, _kind, _pid: (
            route_families.append(family) or (second, None)
        ),
    )
    monkeypatch.setattr(
        claude_router.accounts,
        "upsert_session_lease",
        lambda *_args: None,
    )
    monkeypatch.setattr(
        claude_router.accounts,
        "remove_session_lease",
        lambda *_args: None,
    )
    monkeypatch.setattr(
        claude_router,
        "session_transcript_path",
        lambda candidate: transcript if candidate == session_id else None,
    )
    monkeypatch.setattr(
        claude_router,
        "read_router_state",
        lambda _path: {
            "session_id": session_id,
            "model": "Fable 5",
            "effort": "high",
        },
    )
    monkeypatch.setattr(claude_router.subprocess, "Popen", launch)
    monkeypatch.setattr(claude_router.time, "sleep", lambda _seconds: None)
    monkeypatch.setattr(claude_router, "stop_for_handoff", lambda *_: [])
    monkeypatch.setattr(
        claude_router,
        "set_synchronized_output",
        lambda _enabled: False,
    )
    seeded = []
    monkeypatch.setattr(claude_router, "seed_router_state", lambda _path, times, *_a: seeded.append(list(times)))
    before = int(time.time())

    assert claude_router.run_supervised(
        ["--model", "opus"],
    ) == 0

    # The relaunch onto the second account carries the time of the move.
    assert len(seeded) == 2 and seeded[0] == [] and len(seeded[1]) == 1
    assert before <= seeded[1][0] <= time.time()
    assert limited == [("first@example.com", "org-first")]
    assert route_families == ["fable"]
    assert [launch[1]["env"]["ACCOUNTS_ROUTED_LABEL"] for launch in launches] == [
        "first",
        "second",
    ]
    assert claude_router.option_value(launches[1][0], "--effort") == "high"
    assert launches[1][0][-2:] == ["--resume", session_id]


def test_session_limit_route_is_recomputed_until_a_later_set_target_exists(
    tmp_path,
    monkeypatch,
):
    transcript = tmp_path / "session.jsonl"
    transcript.write_text("")
    first = {
        "profile": "/profiles/first",
        "label": "first",
        "email": "first@example.com",
        "org_uuid": "org-first",
    }
    second = {
        "profile": "/profiles/second",
        "label": "second",
        "email": "second@example.com",
        "org_uuid": "org-second",
    }
    session_id = str(uuid.uuid4())
    mode = {"mode": "auto", "label": None}
    launches = []
    limited = []
    route_modes = []
    sleep_count = 0

    class Child:
        def __init__(self, first_launch):
            self.first_launch = first_launch
            self.polls = 0

        def poll(self):
            self.polls += 1
            if self.first_launch and self.polls <= 2:
                return None
            return 0

        def wait(self):
            return 0

    def sleep(_seconds):
        nonlocal sleep_count
        sleep_count += 1
        if sleep_count == 2:
            mode.update({"mode": "set", "label": "second"})

    def route(_selected, _family, _kind, _pid):
        route_modes.append(mode["mode"])
        return (second, None) if mode["mode"] == "set" else None

    def launch(command, **kwargs):
        launches.append((command, kwargs))
        if len(launches) == 1:
            transcript.write_text(
                json.dumps(
                    {
                        "type": "assistant",
                        "isApiErrorMessage": True,
                        "apiErrorStatus": 429,
                        "error": "rate_limit",
                        "message": {
                            "content": [
                                {
                                    "type": "text",
                                    "text": (
                                        "You've hit your session limit · "
                                        "resets later"
                                    ),
                                }
                            ]
                        },
                    }
                )
                + "\n"
            )
        return Child(first_launch=len(launches) == 1)

    monkeypatch.setattr(
        claude_router,
        "initial_session_args",
        lambda args: ([*args, "--session-id", session_id], session_id),
    )
    monkeypatch.setattr(
        claude_router.accounts,
        "load_mode_snapshot",
        lambda: (dict(mode), (1, 1)),
    )
    monkeypatch.setattr(
        claude_router.accounts,
        "select_profile",
        lambda **_kwargs: first,
    )
    monkeypatch.setattr(
        claude_router.accounts,
        "mark_session_limit",
        lambda email, org_uuid: limited.append((email, org_uuid)),
    )
    monkeypatch.setattr(
        claude_router.accounts,
        "upsert_session_lease",
        lambda *_args: None,
    )
    monkeypatch.setattr(
        claude_router.accounts,
        "remove_session_lease",
        lambda *_args: None,
    )
    monkeypatch.setattr(
        claude_router,
        "session_transcript_path",
        lambda candidate: transcript if candidate == session_id else None,
    )
    monkeypatch.setattr(
        claude_router,
        "read_router_state",
        lambda _path: {
            "session_id": session_id,
            "model": "Opus 5",
            "effort": "max",
        },
    )
    monkeypatch.setattr(claude_router, "session_limit_route", route)
    monkeypatch.setattr(
        claude_router.subprocess,
        "Popen",
        launch,
    )
    monkeypatch.setattr(claude_router.time, "sleep", sleep)
    monkeypatch.setattr(claude_router, "stop_for_handoff", lambda *_: [])
    monkeypatch.setattr(
        claude_router,
        "set_synchronized_output",
        lambda _enabled: False,
    )

    assert claude_router.run_supervised([]) == 0

    assert route_modes == ["auto", "set"]
    assert limited == [("first@example.com", "org-first")]
    assert [launch[1]["env"]["ACCOUNTS_ROUTED_LABEL"] for launch in launches] == [
        "first",
        "second",
    ]
    assert claude_router.option_value(launches[1][0], "--effort") == "max"


@pytest.mark.parametrize(
    "first_child_enters_loop",
    [True, False],
    ids=["alive-for-first-poll", "exits-before-first-poll"],
)
def test_continue_catches_a_limit_written_before_the_session_id_is_known(
    first_child_enters_loop,
    tmp_path,
    monkeypatch,
):
    transcript = tmp_path / "session.jsonl"
    transcript.write_text(
        json.dumps(
            {
                "type": "assistant",
                "timestamp": "2001-09-09T01:46:39+00:00",
                "isApiErrorMessage": True,
                "apiErrorStatus": 429,
                "error": "rate_limit",
                "message": {
                    "content": [
                        {
                            "type": "text",
                            "text": "You've hit your session limit · old",
                        }
                    ]
                },
            }
        )
        + "\n"
    )
    first = {
        "profile": "/profiles/first",
        "label": "first",
        "email": "first@example.com",
        "org_uuid": "org-first",
    }
    second = {
        "profile": "/profiles/second",
        "label": "second",
        "email": "second@example.com",
        "org_uuid": "org-second",
    }
    launches = []
    limited = []
    session_id = str(uuid.uuid4())

    class Child:
        def __init__(self, running_once):
            self.running_once = running_once

        def poll(self):
            if self.running_once:
                self.running_once = False
                return None
            return 0

        def wait(self):
            return 0

    def launch(command, **kwargs):
        launches.append((command, kwargs))
        if len(launches) == 1:
            with transcript.open("a") as handle:
                handle.write(
                    json.dumps(
                        {
                            "type": "assistant",
                            "timestamp": "2001-09-09T01:46:41+00:00",
                            "isApiErrorMessage": True,
                            "apiErrorStatus": 429,
                            "error": "rate_limit",
                            "message": {
                                "content": [
                                    {
                                        "type": "text",
                                        "text": (
                                            "You've hit your session limit · "
                                            "new"
                                        ),
                                    }
                                ]
                            },
                        }
                    )
                    + "\n"
                )
        return Child(
            running_once=len(launches) == 1 and first_child_enters_loop
        )

    monkeypatch.setattr(claude_router.time, "time", lambda: 1_000_000_000.0)
    monkeypatch.setattr(claude_router.time, "sleep", lambda _seconds: None)
    monkeypatch.setattr(
        claude_router.accounts,
        "load_mode_snapshot",
        lambda: ({"mode": "auto", "label": None}, (1, 1)),
    )
    monkeypatch.setattr(
        claude_router.accounts,
        "select_profile",
        lambda **kwargs: None
        if kwargs.get("depart_from")
        else (second if kwargs.get("avoid_labels") else first),
    )
    monkeypatch.setattr(
        claude_router.accounts,
        "mark_session_limit",
        lambda email, org_uuid: limited.append((email, org_uuid)),
    )
    monkeypatch.setattr(
        claude_router.accounts,
        "upsert_session_lease",
        lambda *_args: None,
    )
    monkeypatch.setattr(
        claude_router.accounts,
        "remove_session_lease",
        lambda *_args: None,
    )
    monkeypatch.setattr(
        claude_router,
        "session_transcript_path",
        lambda candidate: transcript if candidate == session_id else None,
    )
    monkeypatch.setattr(
        claude_router,
        "read_router_state",
        lambda _path: {"session_id": session_id, "model": "Fable 5"},
    )
    monkeypatch.setattr(claude_router.subprocess, "Popen", launch)
    monkeypatch.setattr(claude_router, "stop_for_handoff", lambda *_: [])
    monkeypatch.setattr(
        claude_router,
        "set_synchronized_output",
        lambda _enabled: False,
    )

    assert claude_router.run_supervised(
        ["--continue", "--model", "fable"],
    ) == 0

    assert limited == [("first@example.com", "org-first")]
    assert [launch[1]["env"]["ACCOUNTS_ROUTED_LABEL"] for launch in launches] == [
        "first",
        "second",
    ]
    assert launches[1][0][-2:] == ["--resume", session_id]


def test_rendered_model_name_maps_to_a_cli_alias():
    assert claude_router.model_name([], "Opus 5 (1M context)") == "opus"
    assert claude_router.model_name([], "Fable 5.max") == "fable"


# Claude Code's own exit, on the SIGTERM a graceful stop sends, kills every background shell it started.
FAKE_CLAUDE_WITH_A_SHELL = """\
import os, signal, subprocess, sys, time
from pathlib import Path
work = Path(sys.argv[1])
(work / "tasks").mkdir()
with (work / "tasks" / "b7task.output").open("w") as output:
    shell = subprocess.Popen(["sleep", "600"], stdout=output, start_new_session=True)
(work / "shell.pid").write_text(str(shell.pid))
signal.signal(signal.SIGTERM, lambda *_: (os.killpg(shell.pid, signal.SIGTERM), sys.exit(0)))
(work / "ready").touch()
while True:
    time.sleep(1)
"""


def running(pid):
    state = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True)
    return state.returncode == 0 and not state.stdout.strip().startswith("Z")


@pytest.fixture
def claude_with_a_shell(tmp_path):
    script = tmp_path / "fake-claude.py"
    script.write_text(FAKE_CLAUDE_WITH_A_SHELL)
    child = subprocess.Popen([sys.executable, str(script), str(tmp_path)])
    deadline = time.monotonic() + 10
    while not (tmp_path / "ready").exists():
        assert time.monotonic() < deadline
        time.sleep(0.05)
    shell_pid = int((tmp_path / "shell.pid").read_text())
    yield child, shell_pid, tmp_path / "tasks" / "b7task.output"
    if child.poll() is None:
        child.kill()
        child.wait()
    if running(shell_pid):
        os.kill(shell_pid, 9)


def test_handoff_leaves_the_sessions_background_shells_running(claude_with_a_shell):
    child, shell_pid, _output = claude_with_a_shell

    claude_router.stop_for_handoff(child, None, None)

    assert child.poll() is not None
    assert running(shell_pid)


def test_handoff_names_each_background_shell_it_left_running(claude_with_a_shell):
    child, shell_pid, output = claude_with_a_shell

    left = claude_router.stop_for_handoff(child, None, None)

    assert left == [{"pid": shell_pid, "task": "b7task", "output": str(output)}]


def test_synchronized_output_emits_dec_control_bytes_on_a_pty(monkeypatch):
    master_fd, slave_fd = os.openpty()
    stdout = os.fdopen(slave_fd, "w", closefd=False)
    try:
        monkeypatch.setattr(sys, "stdout", stdout)

        assert claude_router.set_synchronized_output(True) is True
        assert claude_router.set_synchronized_output(False) is True

        expected = claude_router.SYNC_OUTPUT_ON + claude_router.SYNC_OUTPUT_OFF
        assert read_exact(master_fd, len(expected)) == expected
    finally:
        stdout.close()
        os.close(slave_fd)
        os.close(master_fd)


def test_handoff_restores_the_terminal_claude_leaves_raw_on_a_pty(monkeypatch):
    master_fd, slave_fd = os.openpty()
    stdout = os.fdopen(slave_fd, "w", closefd=False)
    stdin = os.fdopen(slave_fd, "r", closefd=False)

    class Child:
        pid = 0

        def kill(self):
            pass

        def terminate(self):
            pass

        def wait(self):
            pass

    try:
        monkeypatch.setattr(sys, "stdout", stdout)
        monkeypatch.setattr(sys, "stdin", stdin)
        monkeypatch.setattr(claude_router, "background_shells", lambda _pid: [])
        mode = claude_router.terminal_mode()
        tty.setraw(slave_fd)

        claude_router.stop_for_handoff(Child(), None, mode)

        assert termios.tcgetattr(slave_fd) == mode
        expected = (
            claude_router.SYNC_OUTPUT_ON
            + claude_router.CLAUDE_EXIT_SEQUENCE
            + claude_router.CLEAR_SCREEN
            + claude_router.SYNC_OUTPUT_OFF
        )
        assert read_exact(master_fd, len(expected)) == expected
    finally:
        stdin.close()
        stdout.close()
        os.close(slave_fd)
        os.close(master_fd)


class TranscriptClock:
    def __init__(self, transcript, writes_until):
        self.now = 1000.0
        self.transcript = transcript
        self.writes_until = writes_until
        os.utime(transcript, (self.now, self.now))

    def time(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds
        if self.now < self.writes_until:
            os.utime(self.transcript, (self.now, self.now))


def test_handoff_waits_for_the_transcript_to_settle(tmp_path, monkeypatch):
    transcript = tmp_path / "session.jsonl"
    transcript.write_text("{}\n")
    clock = TranscriptClock(transcript, writes_until=1003.0)
    killed_at = []

    class Child:
        pid = 0

        def kill(self):
            killed_at.append(clock.now)

        def terminate(self):
            killed_at.append(clock.now)

        def wait(self):
            pass

    monkeypatch.setattr(claude_router.time, "time", clock.time)
    monkeypatch.setattr(claude_router.time, "sleep", clock.sleep)
    monkeypatch.setattr(claude_router, "background_shells", lambda _pid: [])

    claude_router.stop_for_handoff(Child(), transcript, None)

    assert killed_at == [pytest.approx(1003.0 + claude_router.TRANSCRIPT_QUIET_S, abs=0.15)]


def test_handoff_stops_a_session_whose_transcript_never_settles(tmp_path, monkeypatch):
    transcript = tmp_path / "session.jsonl"
    transcript.write_text("{}\n")
    clock = TranscriptClock(transcript, writes_until=float("inf"))
    monkeypatch.setattr(claude_router.time, "time", clock.time)
    monkeypatch.setattr(claude_router.time, "sleep", clock.sleep)

    claude_router.wait_for_quiet_transcript(transcript)

    assert clock.now <= 1000.0 + claude_router.TRANSCRIPT_QUIET_CAP_S + 0.15


def test_a_shells_output_file_is_read_from_lsof_where_there_is_no_proc(tmp_path, monkeypatch):
    calls = []

    def run(args, **_kwargs):
        calls.append(args)
        return subprocess.CompletedProcess(args, 0, stdout="p4242\nf1\nn/tmp/s/tasks/b9.output\n")

    monkeypatch.setattr(claude_router.subprocess, "run", run)

    assert claude_router.stdout_target(4242, proc=tmp_path / "no-proc") == "/tmp/s/tasks/b9.output"
    assert calls == [["lsof", "-a", "-p", "4242", "-d", "1", "-Fn"]]


def test_running_supervisor_ignores_advisory_quota_changes(monkeypatch):
    session_id = str(uuid.uuid4())
    selected = {
        "profile": "/profiles/first",
        "label": "first",
        "email": "first@example.com",
        "org_uuid": "org-first",
    }
    launches = []

    class Child:
        def __init__(self):
            self.polls = 0

        def poll(self):
            self.polls += 1
            return None if self.polls == 1 else 0

        def wait(self):
            return 0

    monkeypatch.setattr(
        claude_router,
        "initial_session_args",
        lambda _args: (["--resume", session_id], session_id),
    )
    monkeypatch.setattr(
        claude_router.accounts,
        "select_profile",
        lambda **kwargs: pytest.fail("quota-board refresh must not reroute an auto-mode live session")
        if kwargs.get("depart_from")
        else selected,
    )
    monkeypatch.setattr(
        claude_router.accounts,
        "upsert_session_lease",
        lambda *_args: None,
    )
    monkeypatch.setattr(
        claude_router.accounts,
        "remove_session_lease",
        lambda *_args: None,
    )
    monkeypatch.setattr(
        claude_router.accounts,
        "load_mode_snapshot",
        lambda: ({"mode": "auto", "label": None}, (1, 1)),
    )
    monkeypatch.setattr(
        claude_router.accounts,
        "hard_session_limit_enabled",
        lambda: False,
    )
    monkeypatch.setattr(
        claude_router.subprocess,
        "Popen",
        lambda command, **_kwargs: launches.append(command) or Child(),
    )
    monkeypatch.setattr(claude_router.time, "sleep", lambda _seconds: None)
    monkeypatch.setattr(
        claude_router,
        "read_router_state",
        lambda _path: {
            "session_id": session_id,
            "model": "Opus 5",
            "effort": "max",
        },
    )

    assert claude_router.run_supervised([]) == 0
    assert len(launches) == 1


@pytest.mark.parametrize("strict", [False, True])
def test_hard_session_limit_keeps_ui_open_unless_strict(
    monkeypatch,
    capsys,
    strict,
):
    monkeypatch.setenv("ACCOUNTS_STRICT_QUOTA", "1" if strict else "0")
    session_id = str(uuid.uuid4())
    selected = {
        "profile": "/profiles/first",
        "label": "first",
        "email": "first@example.com",
        "org_uuid": "org-first",
    }
    stopped = []

    class Child:
        polls = 0

        def poll(self):
            self.polls += 1
            return None if self.polls <= 3 else 0

        def wait(self):
            return 0

    monkeypatch.setattr(
        claude_router,
        "initial_session_args",
        lambda _args: (["--resume", session_id], session_id),
    )
    monkeypatch.setattr(
        claude_router.accounts,
        "select_profile",
        lambda **_kwargs: selected,
    )
    monkeypatch.setattr(
        claude_router.accounts,
        "hard_session_limit_enabled",
        lambda: True,
    )
    monkeypatch.setattr(
        claude_router.accounts,
        "profile_session_limit_reached",
        lambda _label: True,
    )
    monkeypatch.setattr(
        claude_router,
        "session_limit_route",
        lambda *_args, **_kwargs: None,
    )
    monkeypatch.setattr(
        claude_router.accounts,
        "load_mode_snapshot",
        lambda: ({"mode": "set", "label": "first"}, (1, 1)),
    )
    monkeypatch.setattr(
        claude_router.accounts,
        "upsert_session_lease",
        lambda *_args: None,
    )
    monkeypatch.setattr(
        claude_router.accounts,
        "remove_session_lease",
        lambda *_args: None,
    )
    monkeypatch.setattr(
        claude_router.subprocess,
        "Popen",
        lambda *_args, **_kwargs: Child(),
    )
    monkeypatch.setattr(claude_router.time, "sleep", lambda _seconds: None)
    monkeypatch.setattr(
        claude_router,
        "read_router_state",
        lambda _path: {"session_id": session_id, "model": "Opus 5"},
    )
    monkeypatch.setattr(
        claude_router,
        "stop_for_handoff",
        lambda child, *_: stopped.append(child) or [],
    )

    assert claude_router.run_supervised(
        ["--dangerously-skip-permissions"]
    ) == (1 if strict else 0)
    assert len(stopped) == int(strict)
    assert ("hard session limit" in capsys.readouterr().err) == strict


def test_opt_in_hard_session_limit_resumes_on_a_safe_account(monkeypatch):
    session_id = str(uuid.uuid4())
    first = {
        "profile": "/profiles/first",
        "label": "first",
        "email": "first@example.com",
        "org_uuid": "org-first",
    }
    second = {
        "profile": "/profiles/second",
        "label": "second",
        "email": "second@example.com",
        "org_uuid": "org-second",
    }
    launches = []
    stopped = []

    class Child:
        def __init__(self, running):
            self.running = running

        def poll(self):
            return None if self.running else 0

        def wait(self):
            return 0

    monkeypatch.setattr(
        claude_router,
        "initial_session_args",
        lambda _args: (["--resume", session_id], session_id),
    )
    monkeypatch.setattr(
        claude_router.accounts,
        "select_profile",
        lambda **_kwargs: first,
    )
    monkeypatch.setattr(
        claude_router.accounts,
        "hard_session_limit_enabled",
        lambda: True,
    )
    monkeypatch.setattr(
        claude_router.accounts,
        "profile_session_limit_reached",
        lambda label: label == "first",
    )
    monkeypatch.setattr(
        claude_router,
        "session_limit_route",
        lambda *_args, **_kwargs: (second, None),
    )
    monkeypatch.setattr(
        claude_router.accounts,
        "load_mode_snapshot",
        lambda: ({"mode": "set", "label": "first"}, (1, 1)),
    )
    monkeypatch.setattr(
        claude_router.accounts,
        "upsert_session_lease",
        lambda *_args: None,
    )
    monkeypatch.setattr(
        claude_router.accounts,
        "remove_session_lease",
        lambda *_args: None,
    )
    monkeypatch.setattr(
        claude_router.subprocess,
        "Popen",
        lambda command, **_kwargs: launches.append(command)
        or Child(len(launches) == 1),
    )
    monkeypatch.setattr(claude_router.time, "sleep", lambda _seconds: None)
    monkeypatch.setattr(
        claude_router,
        "read_router_state",
        lambda _path: {"session_id": session_id, "model": "Opus 5"},
    )
    monkeypatch.setattr(
        claude_router,
        "stop_for_handoff",
        lambda child, *_: stopped.append(child) or [],
    )

    assert claude_router.run_supervised([]) == 0
    assert len(stopped) == 1
    assert len(launches) == 2
    assert launches[1][-2:] == ["--session-id", session_id]


@pytest.mark.parametrize("requested_mode", ["fable", "set"])
def test_running_supervisor_retries_an_unavailable_human_route(
    requested_mode,
    monkeypatch,
):
    session_id = str(uuid.uuid4())
    current = {
        "profile": "/profiles/current",
        "label": "current",
        "email": "current@example.com",
        "org_uuid": "org-current",
    }
    target = {
        "profile": "/profiles/target",
        "label": "target",
        "email": "target@example.com",
        "org_uuid": "org-target",
    }
    mode = {"mode": "auto", "label": None}
    generation = {"value": (1, 1)}
    launches = []
    route_attempts = 0

    class Child:
        def __init__(self, first_launch):
            self.first_launch = first_launch
            self.polls = 0

        def poll(self):
            if not self.first_launch:
                return 0
            self.polls += 1
            return None if self.polls <= 2 else 0

        def wait(self):
            return 0

    def select_profile(**_kwargs):
        nonlocal route_attempts
        if not launches:
            return current
        route_attempts += 1
        return target if route_attempts == 2 else None

    def launch(command, **kwargs):
        launches.append((command, kwargs))
        if len(launches) == 1:
            mode.update(
                {
                    "mode": requested_mode,
                    "label": "target" if requested_mode == "set" else None,
                }
            )
            generation["value"] = (2, 2)
        return Child(first_launch=len(launches) == 1)

    monkeypatch.setattr(
        claude_router,
        "initial_session_args",
        lambda _args: (["--resume", session_id], session_id),
    )
    monkeypatch.setattr(
        claude_router.accounts,
        "load_mode_snapshot",
        lambda: (dict(mode), generation["value"]),
    )
    monkeypatch.setattr(
        claude_router.accounts,
        "select_profile",
        select_profile,
    )
    monkeypatch.setattr(
        claude_router.accounts,
        "upsert_session_lease",
        lambda *_args: None,
    )
    monkeypatch.setattr(
        claude_router.accounts,
        "remove_session_lease",
        lambda *_args: None,
    )
    monkeypatch.setattr(
        claude_router,
        "read_router_state",
        lambda _path: {
            "session_id": session_id,
            "model": "Fable 5" if len(launches) > 1 else "Opus 5",
            "effort": "max",
        },
    )
    monkeypatch.setattr(claude_router.subprocess, "Popen", launch)
    monkeypatch.setattr(claude_router.time, "sleep", lambda _seconds: None)
    monkeypatch.setattr(claude_router, "stop_for_handoff", lambda *_: [])

    assert claude_router.run_supervised([]) == 0
    assert route_attempts == 2
    assert [
        launch[1]["env"]["ACCOUNTS_ROUTED_LABEL"]
        for launch in launches
    ] == ["current", "target"]


def test_fable_mode_launches_directly_on_fable(monkeypatch, tmp_path):
    # A real ~/.claude/settings.json naming a fable model would hide the
    # --model injection this test asserts on.
    monkeypatch.setenv("HOME", str(tmp_path))
    selected = {
        "profile": "/profiles/fable",
        "label": "fable",
        "email": "fable@example.com",
        "org_uuid": "org-fable",
    }
    selections = []
    launches = []

    class Child:
        def poll(self):
            return 0

        def wait(self):
            return 0

    monkeypatch.setattr(
        claude_router.accounts,
        "load_mode_snapshot",
        lambda: ({"mode": "fable", "label": None}, (1, 1)),
    )
    monkeypatch.setattr(
        claude_router.accounts,
        "select_profile",
        lambda **kwargs: selections.append(kwargs) or selected,
    )
    monkeypatch.setattr(
        claude_router.accounts,
        "upsert_session_lease",
        lambda *_args: None,
    )
    monkeypatch.setattr(
        claude_router.accounts,
        "remove_session_lease",
        lambda *_args: None,
    )
    monkeypatch.setattr(
        claude_router.subprocess,
        "Popen",
        lambda command, **kwargs: launches.append((command, kwargs)) or Child(),
    )
    monkeypatch.setenv("CLAUDE_CODE_EFFORT_LEVEL", "max")

    # Bare launch: an explicit non-fable --model is honored instead (see
    # test_fable_mode_honors_an_explicit_opus_launch).
    assert claude_router.run_supervised([]) == 0
    assert selections[0]["require_fable"] is True
    assert launches[0][0][-2:] == ["--model", "fable"]
    assert claude_router.option_value(launches[0][0], "--effort") == "high"
    assert claude_router.option_value(launches[0][0], "--name") == "\u200b"
    assert "CLAUDE_CODE_EFFORT_LEVEL" not in launches[0][1]["env"]
    assert "CLAUDE_ROUTER_ULTRACODE" not in launches[0][1]["env"]


def test_passthrough_preserves_an_explicit_profile(monkeypatch):
    calls = []
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", "/profiles/explicit")
    monkeypatch.setattr(
        claude_router.accounts,
        "select_profile",
        lambda **kwargs: calls.append(("select", kwargs)),
    )
    monkeypatch.setattr(
        claude_router.subprocess,
        "call",
        lambda command, **kwargs: calls.append(("call", command, kwargs)) or 0,
    )

    assert claude_router.run_passthrough(["auth", "status"]) == 0
    assert calls == [("call", ["/real/claude", "auth", "status"], {})]


def test_print_inference_defaults_to_high(monkeypatch):
    calls = []
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", "/profiles/explicit")
    monkeypatch.setattr(
        claude_router.subprocess,
        "call",
        lambda command, **kwargs: calls.append((command, kwargs)) or 0,
    )

    assert claude_router.run_passthrough(
        ["--print", "hello"],
    ) == 0

    assert claude_router.option_value(calls[0][0], "--effort") == "high"


def test_print_explicit_effort_clears_an_inherited_override(monkeypatch):
    calls = []
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", "/profiles/explicit")
    monkeypatch.setenv("CLAUDE_CODE_EFFORT_LEVEL", "max")
    monkeypatch.setattr(
        claude_router.subprocess,
        "call",
        lambda command, **kwargs: calls.append((command, kwargs)) or 0,
    )

    assert claude_router.run_passthrough(
        ["--print", "hello", "--effort", "high"],
    ) == 0

    assert claude_router.option_value(calls[0][0], "--effort") == "high"
    assert "CLAUDE_CODE_EFFORT_LEVEL" not in calls[0][1]["env"]


def test_fable_print_requires_fable_headroom(monkeypatch):
    calls = []
    selected = {
        "profile": "/profiles/fable",
        "label": "fable",
        "email": "fable@example.com",
        "org_uuid": "org-fable",
    }
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    monkeypatch.setattr(
        claude_router.accounts,
        "select_profile",
        lambda **kwargs: calls.append(("select", kwargs)) or selected,
    )
    monkeypatch.setattr(
        claude_router.subprocess,
        "call",
        lambda command, **kwargs: calls.append(("call", command, kwargs)) or 0,
    )

    assert (
        claude_router.run_passthrough(
            ["--model", "fable", "--print", "hello"],
        )
        == 0
    )
    assert calls[0] == ("select", {"require_fable": True, "lease_pid": None})
    assert calls[1][1][:5] == [
        "/real/claude",
        "--model",
        "fable",
        "--print",
        "hello",
    ]
    assert claude_router.option_value(calls[1][1], "--effort") == "high"
    assert calls[1][2]["env"]["CLAUDE_CONFIG_DIR"] == "/profiles/fable"


def test_fable_print_falls_back_to_opus(monkeypatch):
    calls = []
    general = {
        "profile": "/profiles/general",
        "label": "general",
        "email": "general@example.com",
        "org_uuid": "org-general",
    }
    selections = iter([None, general])
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    monkeypatch.setattr(
        claude_router.accounts,
        "select_profile",
        lambda **kwargs: calls.append(("select", kwargs)) or next(selections),
    )
    monkeypatch.setattr(
        claude_router.subprocess,
        "call",
        lambda command, **kwargs: calls.append(("call", command, kwargs)) or 0,
    )

    assert (
        claude_router.run_passthrough(
            ["--model", "fable", "--print", "hello"],
        )
        == 0
    )
    assert calls[:2] == [
        ("select", {"require_fable": True, "lease_pid": None}),
        (
            "select",
            {
                "require_fable": False,
                "prefer_fable": False,
                "lease_pid": None,
            },
        ),
    ]
    assert calls[2][1][:3] == [
        "/real/claude",
        "--print",
        "hello",
    ]
    assert claude_router.option_value(calls[2][1], "--model") == "opus"
    assert claude_router.option_value(calls[2][1], "--effort") == "high"
    assert calls[2][2]["env"]["CLAUDE_CONFIG_DIR"] == "/profiles/general"


def test_passthrough_fails_closed_without_an_authenticated_profile(
    monkeypatch, capsys
):
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    monkeypatch.delenv("ACCOUNTS_STRICT_QUOTA", raising=False)
    monkeypatch.setattr(
        claude_router.accounts,
        "select_profile",
        lambda **_kwargs: None,
    )
    monkeypatch.setattr(
        claude_router.accounts,
        "any_authenticated_profile",
        lambda **_kwargs: None,
    )
    monkeypatch.setattr(
        claude_router.subprocess,
        "call",
        lambda *_args, **_kwargs: pytest.fail("used ambient credentials"),
    )

    assert claude_router.run_passthrough(["--print", "hello"]) == 1
    err = capsys.readouterr().err
    assert "no account has enough quota, and no account is authenticated" in err


def test_passthrough_opens_on_an_authenticated_account_when_quota_is_gone(
    monkeypatch, capsys
):
    general = {
        "profile": "/profiles/general",
        "label": "general",
        "email": "general@example.com",
        "org_uuid": "org-general",
    }
    calls = []
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    monkeypatch.delenv("ACCOUNTS_STRICT_QUOTA", raising=False)
    monkeypatch.setattr(
        claude_router.accounts,
        "select_profile",
        lambda **_kwargs: None,
    )
    monkeypatch.setattr(
        claude_router.accounts,
        "any_authenticated_profile",
        lambda **_kwargs: general,
    )
    monkeypatch.setattr(
        claude_router.subprocess,
        "call",
        lambda command, **kwargs: calls.append((command, kwargs)) or 0,
    )

    assert claude_router.run_passthrough(["--print", "hello"]) == 0
    assert len(calls) == 1
    assert calls[0][1]["env"]["CLAUDE_CONFIG_DIR"] == "/profiles/general"
    err = capsys.readouterr().err
    assert "no account has enough quota" in err
    assert "opening on general anyway" in err


def test_strict_quota_refuses_instead_of_opening_degraded(monkeypatch, capsys):
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    monkeypatch.setenv("ACCOUNTS_STRICT_QUOTA", "1")
    monkeypatch.setattr(
        claude_router.accounts,
        "select_profile",
        lambda **_kwargs: None,
    )
    monkeypatch.setattr(
        claude_router.accounts,
        "any_authenticated_profile",
        lambda **_kwargs: pytest.fail("strict mode consulted the auth fallback"),
    )
    monkeypatch.setattr(
        claude_router.subprocess,
        "call",
        lambda *_args, **_kwargs: pytest.fail("used ambient credentials"),
    )

    assert claude_router.run_passthrough(["--print", "hello"]) == 1
    err = capsys.readouterr().err
    assert "accounts: no account has enough quota\n" in err
    assert "opening on" not in err


def test_supervised_opens_on_an_authenticated_account_when_quota_is_gone(
    monkeypatch, capsys
):
    general = {
        "profile": "/profiles/general",
        "label": "general",
        "email": "general@example.com",
        "org_uuid": "org-general",
    }
    launches = []

    class Child:
        def poll(self):
            return 0

        def wait(self):
            return 0

    monkeypatch.delenv("ACCOUNTS_STRICT_QUOTA", raising=False)
    monkeypatch.setattr(
        claude_router.accounts,
        "load_mode_snapshot",
        lambda: ({"mode": "auto", "label": None}, (1, 1)),
    )
    monkeypatch.setattr(
        claude_router.accounts,
        "select_profile",
        lambda **_kwargs: None,
    )
    monkeypatch.setattr(
        claude_router.accounts,
        "any_authenticated_profile",
        lambda **_kwargs: general,
    )
    monkeypatch.setattr(
        claude_router.accounts,
        "upsert_session_lease",
        lambda *_args: None,
    )
    monkeypatch.setattr(
        claude_router.accounts,
        "remove_session_lease",
        lambda *_args: None,
    )
    monkeypatch.setattr(
        claude_router.subprocess,
        "Popen",
        lambda command, **kwargs: launches.append((command, kwargs)) or Child(),
    )

    assert claude_router.run_supervised([]) == 0
    assert len(launches) == 1
    assert launches[0][1]["env"]["CLAUDE_CONFIG_DIR"] == "/profiles/general"
    assert launches[0][1]["env"]["ACCOUNTS_ROUTED_LABEL"] == "general"
    err = capsys.readouterr().err
    assert "no account has enough quota for this model" in err
    assert "opening on general anyway" in err


def test_supervised_refuses_without_an_authenticated_profile(monkeypatch, capsys):
    monkeypatch.delenv("ACCOUNTS_STRICT_QUOTA", raising=False)
    monkeypatch.setattr(
        claude_router.accounts,
        "load_mode_snapshot",
        lambda: ({"mode": "auto", "label": None}, (1, 1)),
    )
    monkeypatch.setattr(
        claude_router.accounts,
        "select_profile",
        lambda **_kwargs: None,
    )
    monkeypatch.setattr(
        claude_router.accounts,
        "any_authenticated_profile",
        lambda **_kwargs: None,
    )
    monkeypatch.setattr(
        claude_router.subprocess,
        "Popen",
        lambda *_args, **_kwargs: pytest.fail("used ambient credentials"),
    )

    assert claude_router.run_supervised([]) == 1
    err = capsys.readouterr().err
    assert "no account has enough quota for this model, and no account is authenticated" in err


@pytest.mark.parametrize(
    ("reported_effort", "router_marker", "expected_effort"),
    [
        ("xhigh", "1", "ultracode"),
        ("max", "1", "max"),
        ("xhigh", None, "xhigh"),
    ],
)
def test_statusline_publishes_the_live_session_identity_and_effort(
    reported_effort,
    router_marker,
    expected_effort,
    tmp_path,
):
    home = tmp_path / "home"
    (home / ".claude").mkdir(parents=True)
    project = tmp_path / "project"
    project.mkdir()
    # The script hardcodes /tmp/claude; a copy pointed at the test's own directory leaves the machine's alone.
    claude_tmp = tmp_path / "claude"
    claude_tmp.mkdir()
    script = tmp_path / "statusline.sh"
    script.write_text((REPO / "bin" / "statusline.sh").read_text().replace("/tmp/claude", str(claude_tmp)))
    state_path = claude_tmp / f"account-router-{os.getpid()}-{uuid.uuid4().hex}.json"
    fixture = json.loads((REPO / "test" / "fixtures" / "input.json").read_text())
    fixture["workspace"]["current_dir"] = str(project)
    fixture["effort"] = {"level": reported_effort}
    # A login the test did not make, from the caller's profile or its keychain, would replace the routed label.
    env = {key: value for key, value in os.environ.items() if not key.startswith(("ACCOUNTS_", "CLAUDE_"))}
    env.update(
        {
            "HOME": str(home),
            "CLAUDE_CONFIG_DIR": str(home / ".claude"),
            "TZ": "America/Los_Angeles",
            "ACCOUNTS_ROUTER_STATE": str(state_path),
            "ACCOUNTS_ROUTED_LABEL": "first",
            "ACCOUNTS_ROUTED_EMAIL": "first@example.com",
            "ACCOUNTS_ROUTED_ORG_UUID": "org-first",
        }
    )
    if router_marker is not None:
        env["CLAUDE_ROUTER_ULTRACODE"] = router_marker

    subprocess.run(
        ["bash", str(script)],
        input=json.dumps(fixture),
        text=True,
        capture_output=True,
        env=env,
        check=True,
    )

    state = json.loads(state_path.read_text())
    assert state["session_id"] == fixture["session_id"]
    assert state["model"] == fixture["model"]["display_name"]
    assert state["effort"] == expected_effort
    assert state["label"] == "first"


def test_a_statusline_render_keeps_the_routers_move_record(tmp_path):
    home = tmp_path / "home"
    (home / ".claude").mkdir(parents=True)
    project = tmp_path / "project"
    project.mkdir()
    # The script hardcodes /tmp/claude; a copy pointed at the test's own directory leaves the machine's alone.
    claude_tmp = tmp_path / "claude"
    claude_tmp.mkdir()
    script = tmp_path / "statusline.sh"
    script.write_text((REPO / "bin" / "statusline.sh").read_text().replace("/tmp/claude", str(claude_tmp)))
    state_path = claude_tmp / "account-router-1.json"
    state_path.write_text(json.dumps({"handoffs": 25, "handoff_times": [1000, 2000]}))
    fixture = json.loads((REPO / "test" / "fixtures" / "input.json").read_text())
    fixture["workspace"]["current_dir"] = str(project)
    # A supervised session's ACCOUNTS_*/CLAUDE_* vars point the statusline at a real login.
    env = {key: value for key, value in os.environ.items() if not key.startswith(("ACCOUNTS_", "CLAUDE_"))}
    env.update({"HOME": str(home), "ACCOUNTS_ROUTER_STATE": str(state_path)})

    subprocess.run(["bash", str(script)], input=json.dumps(fixture), text=True, capture_output=True, env=env, check=True)

    state = json.loads(state_path.read_text())
    assert (state["session_id"], state["handoffs"], state["handoff_times"]) == (fixture["session_id"], 25, [1000, 2000])


def test_statusline_labels_an_ultracode_session(tmp_path):
    home = tmp_path / "home"
    (home / ".claude").mkdir(parents=True)
    project = tmp_path / "project"
    project.mkdir()
    fixture = json.loads((REPO / "test" / "fixtures" / "input.json").read_text())
    fixture["workspace"]["current_dir"] = str(project)
    fixture["effort"] = {"level": "xhigh"}
    env = {
        key: value
        for key, value in os.environ.items()
        # A supervised session injects ACCOUNTS_*/CLAUDE_* vars that change
        # what the statusline renders; the test env must not inherit them.
        if not key.startswith(("ACCOUNTS_", "CLAUDE_", "STATUSLINE_", "FORMAT"))
    }
    env.update(
        {
            "HOME": str(home),
            "TZ": "America/Los_Angeles",
            "CLAUDE_ROUTER_ULTRACODE": "1",
        }
    )

    result = subprocess.run(
        ["bash", str(REPO / "bin" / "statusline.sh")],
        input=json.dumps(fixture),
        text=True,
        capture_output=True,
        env=env,
        check=True,
    )

    assert ".ultracode" in result.stdout
    assert ".xhigh" not in result.stdout


def test_statusline_keeps_plain_xhigh_distinct_from_ultracode(tmp_path):
    home = tmp_path / "home"
    (home / ".claude").mkdir(parents=True)
    project = tmp_path / "project"
    project.mkdir()
    fixture = json.loads((REPO / "test" / "fixtures" / "input.json").read_text())
    fixture["workspace"]["current_dir"] = str(project)
    fixture["effort"] = {"level": "xhigh"}
    env = os.environ.copy()
    env.update(
        {
            "HOME": str(home),
            "TZ": "America/Los_Angeles",
        }
    )
    env.pop("CLAUDE_ROUTER_ULTRACODE", None)

    result = subprocess.run(
        ["bash", str(REPO / "bin" / "statusline.sh")],
        input=json.dumps(fixture),
        text=True,
        capture_output=True,
        env=env,
        check=True,
    )

    assert ".xhigh" in result.stdout
    assert ".ultracode" not in result.stdout


def test_statusline_uses_the_live_effort_when_ultracode_is_not_active(tmp_path):
    home = tmp_path / "home"
    (home / ".claude").mkdir(parents=True)
    project = tmp_path / "project"
    project.mkdir()
    fixture = json.loads((REPO / "test" / "fixtures" / "input.json").read_text())
    fixture["workspace"]["current_dir"] = str(project)
    fixture["effort"] = {"level": "max"}
    env = os.environ.copy()
    env.update(
        {
            "HOME": str(home),
            "TZ": "America/Los_Angeles",
            "CLAUDE_ROUTER_ULTRACODE": "1",
        }
    )

    result = subprocess.run(
        ["bash", str(REPO / "bin" / "statusline.sh")],
        input=json.dumps(fixture),
        text=True,
        capture_output=True,
        env=env,
        check=True,
    )

    assert ".max" in result.stdout
    assert ".ultracode" not in result.stdout


def test_statusline_tracks_effort_transitions_in_router_state(tmp_path, monkeypatch):
    home = tmp_path / "home"
    (home / ".claude").mkdir(parents=True)
    project = tmp_path / "project"
    project.mkdir()
    state_path = Path(
        f"/tmp/claude/account-router-{os.getpid()}-{uuid.uuid4().hex}.json"
    )
    fixture = json.loads((REPO / "test" / "fixtures" / "input.json").read_text())
    fixture["workspace"]["current_dir"] = str(project)
    env = os.environ.copy()
    env.update(
        {
            "HOME": str(home),
            "TZ": "America/Los_Angeles",
            "ACCOUNTS_ROUTER_STATE": str(state_path),
            "ACCOUNTS_ROUTED_LABEL": "first",
            "ACCOUNTS_ROUTED_EMAIL": "first@example.com",
            "ACCOUNTS_ROUTED_ORG_UUID": "org-first",
            "CLAUDE_ROUTER_ULTRACODE": "1",
        }
    )

    try:
        outputs = []
        for reported, expected in (
            ("xhigh", "ultracode"),
            ("max", "max"),
            ("xhigh", "xhigh"),
        ):
            fixture["effort"] = {"level": reported}
            result = subprocess.run(
                ["bash", str(REPO / "bin" / "statusline.sh")],
                input=json.dumps(fixture),
                text=True,
                capture_output=True,
                env=env,
                check=True,
            )
            outputs.append(result.stdout)
            assert json.loads(state_path.read_text())["effort"] == expected

        assert ".ultracode" in outputs[0]
        assert ".max" in outputs[1]
        assert ".xhigh" in outputs[2]
        assert ".ultracode" not in outputs[2]

        handoff_args = claude_router.resume_session_args(
            ["--effort", "ultracode"],
            fixture["session_id"],
            effort_override=json.loads(state_path.read_text())["effort"],
        )
        monkeypatch.setenv("CLAUDE_ROUTER_ULTRACODE", "1")
        handoff_env = claude_router.routed_environment(
            {
                "profile": "/profiles/second",
                "label": "second",
                "email": "second@example.com",
                "org_uuid": "org-second",
            },
            tmp_path / "router-state.json",
            handoff_args,
        )
        assert claude_router.option_value(handoff_args, "--effort") == "xhigh"
        assert "CLAUDE_ROUTER_ULTRACODE" not in handoff_env
    finally:
        state_path.unlink(missing_ok=True)


def test_advisory_usage_at_the_wall_hands_off_a_running_session(tmp_path):
    # Inverts the rule this test previously pinned. Holding a live session until
    # a real 429 meant riding an account to exhaustion with idle accounts on the
    # board, and the 429 costs more than the stop-and-resume it was avoiding: it
    # ends the turn AND locks the account out for hours. Departure is gated at
    # DEPART_PCT, well above the bar for merely being unfit to receive work, so
    # mid-range advisory noise still moves nothing.
    home = tmp_path / "home"
    claude_dir = home / ".claude"
    accounts_dir = home / ".accounts"
    claude_dir.mkdir(parents=True)
    accounts_dir.mkdir()
    (home / ".claude.json").write_text('{"hasCompletedOnboarding":true}')
    (claude_dir / "settings.json").write_text('{"model":"opus"}')
    blobs = {
        "version": 1,
        "accounts": {
            "first": {
                "blob": _blob("first"),
                "email": "first@example.com",
                "org_uuid": "org-first",
            },
            "second": {
                "blob": _blob("second"),
                "email": "second@example.com",
                "org_uuid": "org-second",
            },
        },
    }
    (accounts_dir / "blobs.json").write_text(json.dumps(blobs))
    (accounts_dir / "mode.json").write_text('{"mode":"auto","label":null}')
    resets_path = claude_dir / "account-resets.json"
    resets_path.write_text(
        json.dumps(
            {
                "first@example.com|org-first": {
                    "five_hour_pct": 10,
                    "seven_day_pct": 10,
                    "last_seen": time.time(),
                },
                "second@example.com|org-second": {
                    "five_hour_pct": 20,
                    "seven_day_pct": 20,
                    "last_seen": time.time(),
                },
            }
        )
    )
    log_path = tmp_path / "launches.jsonl"
    fake_claude = tmp_path / "fake-claude"
    fake_claude.write_text(
        "#!/usr/bin/env python3\n"
        "import json, os, signal, sys, time\n"
        "from pathlib import Path\n"
        "args = sys.argv[1:]\n"
        "sid = None\n"
        "for flag in ('--session-id', '--resume'):\n"
        "    if flag in args:\n"
        "        sid = args[args.index(flag) + 1]\n"
        "with Path(os.environ['ROUTER_TEST_LOG']).open('a') as f:\n"
        "    f.write(json.dumps({'args': args, 'label': os.environ['ACCOUNTS_ROUTED_LABEL']}) + '\\n')\n"
        "Path(os.environ['ACCOUNTS_ROUTER_STATE']).write_text(\n"
        "    json.dumps({'session_id': sid, 'model': 'Opus', 'effort': 'high'})\n"
        ")\n"
        "count = len(Path(os.environ['ROUTER_TEST_LOG']).read_text().splitlines())\n"
        "if count == 1:\n"
        "    time.sleep(0.5)\n"
    )
    fake_claude.chmod(0o755)
    env = os.environ.copy()
    env.update(
        {
            "HOME": str(home),
            "CLAUDE_REAL_BIN": str(fake_claude),
            "ACCOUNTS_ROUTER_INTERVAL": "0.05",
            "ROUTER_TEST_LOG": str(log_path),
            "PYTHONPATH": str(REPO / "bin"),
        }
    )
    process = subprocess.Popen(
        [sys.executable, str(REPO / "bin" / "claude-router.py")],
        cwd=tmp_path,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    deadline = time.time() + 5
    while time.time() < deadline and not log_path.exists():
        time.sleep(0.02)
    assert log_path.exists()
    resets_path.write_text(
        json.dumps(
            {
                "first@example.com|org-first": {
                    "five_hour_pct": 90,
                    "seven_day_pct": 10,
                    "last_seen": time.time(),
                },
                "second@example.com|org-second": {
                    "five_hour_pct": 20,
                    "seven_day_pct": 20,
                    "last_seen": time.time(),
                },
            }
        )
    )

    stdout, stderr = process.communicate(timeout=10)
    launches = [json.loads(line) for line in log_path.read_text().splitlines()]

    assert process.returncode == 0
    assert stdout == ""
    assert stderr == ""
    assert [launch["label"] for launch in launches] == ["first", "second"]
    assert launches[0]["args"][-2] == "--session-id"
    # Same session, new account. A transcript-less session is re-issued by id
    # rather than resumed, so identity is the property worth pinning here.
    assert launches[1]["args"][-1] == launches[0]["args"][-1]


def test_mode_change_before_first_transcript_reuses_the_new_session_id(tmp_path):
    home = tmp_path / "home"
    claude_dir = home / ".claude"
    accounts_dir = home / ".accounts"
    claude_dir.mkdir(parents=True)
    accounts_dir.mkdir()
    (home / ".claude.json").write_text('{"hasCompletedOnboarding":true}')
    (claude_dir / "settings.json").write_text('{"model":"opus"}')
    (accounts_dir / "blobs.json").write_text(
        json.dumps(
            {
                "version": 1,
                "accounts": {
                    "general": {
                        "blob": _blob("general"),
                        "email": "general@example.com",
                        "org_uuid": "org-general",
                    },
                    "fable": {
                        "blob": _blob("fable"),
                        "email": "fable@example.com",
                        "org_uuid": "org-fable",
                    },
                },
            }
        )
    )
    mode_path = accounts_dir / "mode.json"
    mode_path.write_text('{"mode":"auto","label":null}')
    (claude_dir / "account-resets.json").write_text(
        json.dumps(
            {
                "general@example.com|org-general": {
                    "five_hour_pct": 10,
                    "seven_day_pct": 10,
                    "fable_pct": 100,
                    "last_seen": time.time(),
                },
                "fable@example.com|org-fable": {
                    "five_hour_pct": 20,
                    "seven_day_pct": 20,
                    "fable_pct": 20,
                    "last_seen": time.time(),
                },
            }
        )
    )
    log_path = tmp_path / "launches.jsonl"
    fake_claude = tmp_path / "fake-claude"
    fake_claude.write_text(
        "#!/usr/bin/env python3\n"
        "import json, os, signal, sys, time\n"
        "from pathlib import Path\n"
        "args = sys.argv[1:]\n"
        "sid = None\n"
        "for flag in ('--session-id', '--resume'):\n"
        "    if flag in args:\n"
        "        sid = args[args.index(flag) + 1]\n"
        "label = os.environ['ACCOUNTS_ROUTED_LABEL']\n"
        "with Path(os.environ['ROUTER_TEST_LOG']).open('a') as f:\n"
        "    f.write(json.dumps({'args': args, 'label': label}) + '\\n')\n"
        "model = 'Fable 5.max' if 'fable' in args else 'Opus 5.max'\n"
        "Path(os.environ['ACCOUNTS_ROUTER_STATE']).write_text(\n"
        "    json.dumps({'session_id': sid, 'model': model, 'effort': 'high'})\n"
        ")\n"
        "count = len(Path(os.environ['ROUTER_TEST_LOG']).read_text().splitlines())\n"
        "if count == 1:\n"
        "    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))\n"
        "    deadline = time.time() + 2\n"
        "    while time.time() < deadline: time.sleep(0.05)\n"
    )
    fake_claude.chmod(0o755)
    env = os.environ.copy()
    env.update(
        {
            "HOME": str(home),
            "CLAUDE_REAL_BIN": str(fake_claude),
            "ACCOUNTS_ROUTER_INTERVAL": "0.05",
            "ROUTER_TEST_LOG": str(log_path),
            "PYTHONPATH": str(REPO / "bin"),
        }
    )
    process = subprocess.Popen(
        [sys.executable, str(REPO / "bin" / "claude-router.py")],
        cwd=tmp_path,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    deadline = time.time() + 5
    while time.time() < deadline and not log_path.exists():
        time.sleep(0.02)
    assert log_path.exists()
    changed = mode_path.with_name("mode.new")
    changed.write_text('{"mode":"fable","label":null}')
    changed.replace(mode_path)

    stdout, stderr = process.communicate(timeout=10)
    launches = [json.loads(line) for line in log_path.read_text().splitlines()]

    assert process.returncode == 0
    assert stdout == ""
    assert stderr == ""
    assert [launch["label"] for launch in launches] == ["general", "fable"]
    first_session = launches[0]["args"][-1]
    assert launches[1]["args"][
        launches[1]["args"].index("--effort") + 1
    ] == "high"
    assert launches[1]["args"][-4:] == [
        "--model",
        "fable",
        "--session-id",
        first_session,
    ]


def test_fable_ignores_general_ceilings_until_fable_usage_is_full(tmp_path):
    home = tmp_path / "home"
    claude_dir = home / ".claude"
    accounts_dir = home / ".accounts"
    claude_dir.mkdir(parents=True)
    accounts_dir.mkdir()
    (home / ".claude.json").write_text('{"hasCompletedOnboarding":true}')
    (claude_dir / "settings.json").write_text('{"model":"fable"}')
    (accounts_dir / "blobs.json").write_text(
        json.dumps(
            {
                "version": 1,
                "accounts": {
                    "first": {
                        "blob": _blob("first"),
                        "email": "first@example.com",
                        "org_uuid": "org-first",
                    },
                    "second": {
                        "blob": _blob("second"),
                        "email": "second@example.com",
                        "org_uuid": "org-second",
                    },
                },
            }
        )
    )
    (accounts_dir / "mode.json").write_text('{"mode":"auto","label":null}')
    resets_path = claude_dir / "account-resets.json"
    resets_path.write_text(
        json.dumps(
            {
                "first@example.com|org-first": {
                    "five_hour_pct": 100,
                    "seven_day_pct": 100,
                    "fable_pct": 10,
                    "last_seen": time.time(),
                },
                "second@example.com|org-second": {
                    "five_hour_pct": 20,
                    "seven_day_pct": 20,
                    "fable_pct": 100,
                    "last_seen": time.time(),
                },
            }
        )
    )
    log_path = tmp_path / "launches.jsonl"
    fake_claude = tmp_path / "fake-claude"
    fake_claude.write_text(
        "#!/usr/bin/env python3\n"
        "import json, os, signal, sys, time\n"
        "from pathlib import Path\n"
        "args = sys.argv[1:]\n"
        "sid = None\n"
        "for flag in ('--session-id', '--resume'):\n"
        "    if flag in args:\n"
        "        sid = args[args.index(flag) + 1]\n"
        "label = os.environ['ACCOUNTS_ROUTED_LABEL']\n"
        "with Path(os.environ['ROUTER_TEST_LOG']).open('a') as f:\n"
        "    f.write(json.dumps({'args': args, 'label': label}) + '\\n')\n"
        "model = 'Opus' if 'opus' in args else 'Fable 5.max'\n"
        "Path(os.environ['ACCOUNTS_ROUTER_STATE']).write_text(\n"
        "    json.dumps({'session_id': sid, 'model': model, 'effort': 'max'})\n"
        ")\n"
        "count = len(Path(os.environ['ROUTER_TEST_LOG']).read_text().splitlines())\n"
        "if count == 1:\n"
        "    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))\n"
        "    while True: time.sleep(0.05)\n"
    )
    fake_claude.chmod(0o755)
    env = os.environ.copy()
    env.update(
        {
            "HOME": str(home),
            "CLAUDE_REAL_BIN": str(fake_claude),
            "ACCOUNTS_ROUTER_INTERVAL": "0.05",
            "ROUTER_TEST_LOG": str(log_path),
            "PYTHONPATH": str(REPO / "bin"),
        }
    )
    process = subprocess.Popen(
        [sys.executable, str(REPO / "bin" / "claude-router.py")],
        cwd=tmp_path,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    deadline = time.time() + 5
    while time.time() < deadline and not log_path.exists():
        time.sleep(0.02)
    assert log_path.exists()
    resets_path.write_text(
        json.dumps(
            {
                "first@example.com|org-first": {
                    "five_hour_pct": 100,
                    "seven_day_pct": 100,
                    "fable_pct": 100,
                    "last_seen": time.time(),
                },
                "second@example.com|org-second": {
                    "five_hour_pct": 20,
                    "seven_day_pct": 20,
                    "fable_pct": 100,
                    "last_seen": time.time(),
                },
            }
        )
    )

    stdout, stderr = process.communicate(timeout=10)
    launches = [json.loads(line) for line in log_path.read_text().splitlines()]

    assert process.returncode == 0
    assert stdout == ""
    assert stderr == ""
    assert [launch["label"] for launch in launches] == ["first", "second"]
    first_session = launches[0]["args"][-1]
    assert launches[1]["args"][
        launches[1]["args"].index("--effort") + 1
    ] == "max"
    assert launches[1]["args"][-4:] == [
        "--model",
        "opus",
        "--session-id",
        first_session,
    ]


def _pin_test_harness(monkeypatch, session_id, selections):
    monkeypatch.setattr(
        claude_router,
        "initial_session_args",
        lambda args: ([*args, "--session-id", session_id], session_id),
    )
    monkeypatch.setattr(
        claude_router.accounts,
        "select_profile",
        lambda **kwargs: selections.append(kwargs)
        or {
            "profile": "/profiles/first",
            "label": "first",
            "email": "first@example.com",
            "org_uuid": "org-first",
        },
    )
    monkeypatch.setattr(
        claude_router.accounts, "upsert_session_lease", lambda *_args: None
    )
    monkeypatch.setattr(
        claude_router.accounts, "remove_session_lease", lambda *_args: None
    )
    monkeypatch.setattr(
        claude_router, "session_transcript_path", lambda _candidate: None
    )
    monkeypatch.setattr(claude_router.time, "sleep", lambda _seconds: None)
    monkeypatch.setattr(
        claude_router, "set_synchronized_output", lambda _enabled: False
    )


def test_fable_mode_honors_an_explicit_opus_launch(monkeypatch):
    session_id = str(uuid.uuid4())
    selections = []
    launches = []

    class Child:
        def poll(self):
            return 0

        def wait(self):
            return 0

    monkeypatch.setattr(
        claude_router.accounts,
        "load_mode_snapshot",
        lambda: ({"mode": "fable", "label": None}, (1, 1)),
    )
    monkeypatch.setattr(
        claude_router.subprocess,
        "Popen",
        lambda command, **kwargs: launches.append(command) or Child(),
    )
    monkeypatch.setattr(claude_router, "read_router_state", lambda _path: {})
    _pin_test_harness(monkeypatch, session_id, selections)

    assert claude_router.run_supervised(["--model", "opus"]) == 0

    assert len(launches) == 1
    assert claude_router.option_value(launches[0], "--model") == "opus"
    assert selections[0].get("require_fable") is False


def test_fable_mode_keeps_a_live_sonnet_switch(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    session_id = str(uuid.uuid4())
    selections = []
    launches = []
    handoffs = []
    polls = []

    class Child:
        def poll(self):
            polls.append(True)
            return None if len(polls) < 4 else 0

        def wait(self):
            return 0

    monkeypatch.setattr(
        claude_router.accounts,
        "load_mode_snapshot",
        lambda: ({"mode": "fable", "label": None}, (1, 1)),
    )
    monkeypatch.setattr(
        claude_router.subprocess,
        "Popen",
        lambda command, **kwargs: launches.append(command) or Child(),
    )
    monkeypatch.setattr(
        claude_router,
        "read_router_state",
        lambda _path: {"session_id": session_id, "model": "Sonnet 4.5"},
    )
    monkeypatch.setattr(
        claude_router, "stop_for_handoff", lambda child, *_: handoffs.append(child) or []
    )
    _pin_test_harness(monkeypatch, session_id, selections)

    assert claude_router.run_supervised([]) == 0

    assert claude_router.option_value(launches[0], "--model") == "fable"
    assert len(launches) == 1
    assert handoffs == []
    assert not [s for s in selections[1:] if s.get("require_fable")]


def test_reissued_fable_mode_promotes_a_pinned_session(monkeypatch):
    session_id = str(uuid.uuid4())
    selections = []
    launches = []
    generations = []

    class Child:
        def __init__(self, running):
            self.running = running

        def poll(self):
            return None if self.running else 0

        def wait(self):
            return 0

    def load_mode_snapshot():
        generations.append(True)
        generation = (1, 1) if len(generations) < 3 else (2, 2)
        return {"mode": "fable", "label": None}, generation

    monkeypatch.setattr(
        claude_router.accounts, "load_mode_snapshot", load_mode_snapshot
    )
    monkeypatch.setattr(
        claude_router.subprocess,
        "Popen",
        lambda command, **kwargs: launches.append(command)
        or Child(running=len(launches) == 1),
    )
    monkeypatch.setattr(
        claude_router,
        "read_router_state",
        lambda _path: {"session_id": session_id, "model": "Sonnet 4.5"},
    )
    monkeypatch.setattr(claude_router, "stop_for_handoff", lambda *_: [])
    _pin_test_harness(monkeypatch, session_id, selections)

    assert claude_router.run_supervised([]) == 0

    assert len(launches) == 2
    assert claude_router.option_value(launches[1], "--model") == "fable"
    assert launches[1][-2:] == ["--session-id", session_id]


def test_a_relaunch_tells_the_session_which_background_shells_kept_running(
    monkeypatch, tmp_path
):
    session_id = str(uuid.uuid4())
    launches = []
    generations = []
    transcript = tmp_path / f"{session_id}.jsonl"
    transcript.write_text('{"type":"user"}\n')

    class Child:
        def __init__(self, running):
            self.running = running

        def poll(self):
            return None if self.running else 0

        def wait(self):
            return 0

    def load_mode_snapshot():
        generations.append(True)
        generation = (1, 1) if len(generations) < 3 else (2, 2)
        return {"mode": "fable", "label": None}, generation

    monkeypatch.setenv("ACCOUNTS_HANDOFF_NOTICE", "1")
    monkeypatch.setattr(claude_router.accounts, "load_mode_snapshot", load_mode_snapshot)
    monkeypatch.setattr(
        claude_router.subprocess,
        "Popen",
        lambda command, **kwargs: launches.append(command)
        or Child(running=len(launches) == 1),
    )
    monkeypatch.setattr(
        claude_router,
        "read_router_state",
        lambda _path: {"session_id": session_id, "model": "Sonnet 4.5"},
    )
    monkeypatch.setattr(
        claude_router,
        "stop_for_handoff",
        lambda *_: [{"pid": 42, "task": "b7", "output": "/t/tasks/b7.output"}],
    )
    _pin_test_harness(monkeypatch, session_id, [])
    monkeypatch.setattr(claude_router, "session_transcript_path", lambda _s: transcript)

    assert claude_router.run_supervised([]) == 0

    assert launches[1][-1].endswith(
        " Its background shells were left running: task b7 (pid 42, output /t/tasks/b7.output)."
        " Claude Code reports them stopped and sends no completion notice for them, so read"
        " each output file and check its pid rather than starting it again."
    )


def test_router_imposed_opus_fallback_still_recovers_to_fable(monkeypatch):
    # Fable exhausted at launch -> the router falls back to Opus itself. That is
    # NOT a user pin: when a Fable account frees up it must return to Fable, with
    # no mode-generation bump. Guards the load-bearing auto-recovery invariant.
    session_id = str(uuid.uuid4())
    selections = []
    launches = []
    fable = {"profile": "/p/fable", "label": "fable",
             "email": "fable@example.com", "org_uuid": "org-fable"}
    opus = {"profile": "/p/opus", "label": "opus",
            "email": "opus@example.com", "org_uuid": "org-opus"}

    class Child:
        def __init__(self, running):
            self.running = running

        def poll(self):
            return None if self.running else 0

        def wait(self):
            return 0

    fable_asks = []

    def select_profile(**kwargs):
        selections.append(kwargs)
        if kwargs.get("require_fable"):
            fable_asks.append(True)
            return None if len(fable_asks) == 1 else fable
        return opus

    monkeypatch.setattr(
        claude_router.accounts,
        "load_mode_snapshot",
        lambda: ({"mode": "fable", "label": None}, (1, 1)),
    )
    monkeypatch.setattr(claude_router.accounts, "select_profile", select_profile)
    monkeypatch.setattr(
        claude_router.accounts, "upsert_session_lease", lambda *_a: None
    )
    monkeypatch.setattr(
        claude_router.accounts, "remove_session_lease", lambda *_a: None
    )
    monkeypatch.setattr(
        claude_router,
        "initial_session_args",
        lambda args: ([*args, "--session-id", session_id], session_id),
    )
    monkeypatch.setattr(
        claude_router, "session_transcript_path", lambda _c: None
    )
    monkeypatch.setattr(claude_router.time, "sleep", lambda _s: None)
    monkeypatch.setattr(
        claude_router, "set_synchronized_output", lambda _e: False
    )
    monkeypatch.setattr(claude_router, "stop_for_handoff", lambda *_: [])
    monkeypatch.setattr(
        claude_router.subprocess,
        "Popen",
        lambda command, **kwargs: launches.append(command)
        or Child(running=len(launches) == 1),
    )
    monkeypatch.setattr(
        claude_router,
        "read_router_state",
        lambda _path: {
            "session_id": session_id,
            "model": "Opus 4.5" if len(launches) <= 1 else "Fable 5",
        },
    )

    assert claude_router.run_supervised([]) == 0

    assert len(launches) == 2
    assert claude_router.option_value(launches[0], "--model") == "opus"
    assert claude_router.option_value(launches[1], "--model") == "fable"
    assert launches[1][-2:] == ["--session-id", session_id]


def test_live_switch_back_to_fable_clears_the_pin(monkeypatch):
    # Sonnet pins the session; switching back to /model fable clears the pin so
    # normal Fable account handoff resumes.
    session_id = str(uuid.uuid4())
    selections = []
    launches = []
    handoffs = []
    polls = []
    first = {"profile": "/p/first", "label": "first",
             "email": "first@example.com", "org_uuid": "org-first"}
    second = {"profile": "/p/second", "label": "second",
              "email": "second@example.com", "org_uuid": "org-second"}

    class Child:
        def poll(self):
            polls.append(True)
            return None if len(polls) < 4 else 0

        def wait(self):
            return 0

    def select_profile(**kwargs):
        selections.append(kwargs)
        # hand off once (first -> second), then settle
        if kwargs.get("depart_from") is not None:
            return second if kwargs["depart_from"] == "first" else None
        return second if kwargs.get("avoid_labels") else first

    # poll 1 renders Sonnet (pins); poll 2+ renders Fable (clears pin)
    def read_state(_path):
        model = "Sonnet 4.5" if len(polls) < 2 else "Fable 5"
        return {"session_id": session_id, "model": model}

    monkeypatch.setattr(
        claude_router.accounts,
        "load_mode_snapshot",
        lambda: ({"mode": "fable", "label": None}, (1, 1)),
    )
    monkeypatch.setattr(claude_router.accounts, "select_profile", select_profile)
    monkeypatch.setattr(
        claude_router.accounts, "profile_fable_exhausted", lambda _l: False
    )
    monkeypatch.setattr(
        claude_router.accounts, "upsert_session_lease", lambda *_a: None
    )
    monkeypatch.setattr(
        claude_router.accounts, "remove_session_lease", lambda *_a: None
    )
    monkeypatch.setattr(
        claude_router,
        "initial_session_args",
        lambda args: ([*args, "--session-id", session_id], session_id),
    )
    monkeypatch.setattr(
        claude_router, "session_transcript_path", lambda _c: None
    )
    monkeypatch.setattr(claude_router.time, "sleep", lambda _s: None)
    monkeypatch.setattr(
        claude_router, "set_synchronized_output", lambda _e: False
    )
    monkeypatch.setattr(
        claude_router, "stop_for_handoff", lambda c, *_: handoffs.append(c) or []
    )
    monkeypatch.setattr(
        claude_router.subprocess,
        "Popen",
        lambda command, **kwargs: launches.append(command)
        or Child(),
    )
    monkeypatch.setattr(claude_router, "read_router_state", read_state)

    assert claude_router.run_supervised([]) == 0

    # handoff fired only after the switch back to fable, and carried fable
    assert len(handoffs) == 1
    assert claude_router.option_value(launches[-1], "--model") == "fable"
    assert launches[-1][-2:] == ["--session-id", session_id]


def test_live_pane_pin_handoffs_only_this_supervisor_and_resumes_session(monkeypatch):
    session_id = str(uuid.uuid4())
    first = {"profile": "/p/first", "label": "first", "email": "first@x", "org_uuid": "o1"}
    second = {"profile": "/p/second", "label": "second", "email": "second@x", "org_uuid": "o2"}
    snapshots = iter(
        [
            ({"mode": "auto", "label": None, "global_generation": 1, "policy_scope": "global"}, (1, None)),
            ({"mode": "set", "label": "second", "global_generation": 1, "policy_scope": "pane"}, (1, (2, 3))),
        ]
    )
    launches = []
    selections = []

    class Child:
        def __init__(self, running):
            self.running = running

        def poll(self):
            return None if self.running else 0

        def wait(self):
            return 0

    monkeypatch.setattr(claude_router.accounts, "load_mode_snapshot", lambda: next(snapshots))
    monkeypatch.setattr(
        claude_router.accounts,
        "select_profile",
        lambda **kwargs: second if kwargs.get("avoid_labels") else first,
    )
    monkeypatch.setattr(
        claude_router.subprocess,
        "Popen",
        lambda command, **kwargs: launches.append(command) or Child(len(launches) == 1),
    )
    monkeypatch.setattr(claude_router, "read_router_state", lambda _path: {"session_id": session_id})
    monkeypatch.setattr(claude_router, "stop_for_handoff", lambda *_: [])
    _pin_test_harness(monkeypatch, session_id, selections)
    monkeypatch.setattr(
        claude_router.accounts,
        "select_profile",
        lambda **kwargs: selections.append(kwargs)
        or (first if len(selections) == 1 else second),
    )

    assert claude_router.run_supervised([]) == 0
    assert len(launches) == 2
    assert launches[1][-2:] == ["--session-id", session_id]


def test_global_generation_change_on_the_current_account_keeps_the_child_running(monkeypatch):
    session_id = str(uuid.uuid4())
    first = {"profile": "/p/first", "label": "first", "email": "first@x", "org_uuid": "o1"}
    calls = []
    launches = []
    snapshots = iter(
        [
            ({"mode": "set", "label": "first", "global_generation": 1, "policy_scope": "pane"}, (1, (2, 3))),
            ({"mode": "set", "label": "first", "global_generation": 2, "policy_scope": "global"}, (2, None)),
        ]
    )

    class Child:
        def __init__(self, running):
            self.running = running

        def poll(self):
            calls.append(True)
            return None if self.running and len(calls) == 1 else 0

        def wait(self):
            return 0

    monkeypatch.setattr(claude_router.accounts, "load_mode_snapshot", lambda: next(snapshots))
    monkeypatch.setattr(
        claude_router.subprocess,
        "Popen",
        lambda command, **_kwargs: launches.append(command)
        or Child(len(launches) == 1),
    )
    monkeypatch.setattr(claude_router, "read_router_state", lambda _path: {"session_id": session_id})
    monkeypatch.setattr(claude_router, "stop_for_handoff", lambda *_: [])
    selections = []
    _pin_test_harness(monkeypatch, session_id, selections)
    monkeypatch.setattr(claude_router.accounts, "select_profile", lambda **kwargs: first)

    assert claude_router.run_supervised([]) == 0
    assert len(launches) == 1


def test_reissued_fable_mode_on_the_current_fable_account_keeps_the_child_running(monkeypatch):
    session_id = str(uuid.uuid4())
    first = {"profile": "/p/first", "label": "first", "email": "first@x", "org_uuid": "o1"}
    calls = []
    launches = []
    snapshots = iter(
        [
            ({"mode": "fable", "label": None, "global_generation": 1, "policy_scope": "global"}, (1, None)),
            ({"mode": "fable", "label": None, "global_generation": 2, "policy_scope": "global"}, (2, None)),
        ]
    )

    class Child:
        def __init__(self, running):
            self.running = running

        def poll(self):
            calls.append(True)
            return None if self.running and len(calls) == 1 else 0

        def wait(self):
            return 0

    monkeypatch.setattr(claude_router.accounts, "load_mode_snapshot", lambda: next(snapshots))
    monkeypatch.setattr(
        claude_router.subprocess,
        "Popen",
        lambda command, **_kwargs: launches.append(command)
        or Child(len(launches) == 1),
    )
    monkeypatch.setattr(claude_router, "read_router_state", lambda _path: {"session_id": session_id})
    monkeypatch.setattr(claude_router, "stop_for_handoff", lambda *_: [])
    _pin_test_harness(monkeypatch, session_id, [])
    monkeypatch.setattr(claude_router.accounts, "select_profile", lambda **kwargs: first)

    assert claude_router.run_supervised([]) == 0
    assert len(launches) == 1
    assert claude_router.option_value(launches[0], "--model") == "fable"


def test_accounts_pin_is_launch_only_for_a_live_supervisor(monkeypatch):
    session_id = str(uuid.uuid4())
    selected = {"profile": "/p/first", "label": "first", "email": "first@x", "org_uuid": "o1"}

    class Child:
        def poll(self):
            return 0

        def wait(self):
            return 0

    monkeypatch.setenv("ACCOUNTS_PIN", "first")
    monkeypatch.setattr(
        claude_router.accounts,
        "load_mode_snapshot",
        lambda: ({"mode": "auto", "label": None}, (1, None)),
    )
    monkeypatch.setattr(claude_router.subprocess, "Popen", lambda *_args, **_kwargs: Child())
    monkeypatch.setattr(claude_router, "read_router_state", lambda _path: {})
    _pin_test_harness(monkeypatch, session_id, [])
    monkeypatch.setattr(claude_router.accounts, "select_profile", lambda **kwargs: selected)

    assert claude_router.run_supervised([]) == 0
    assert "ACCOUNTS_PIN" not in os.environ


def owned_by(org, account="someone", via="login"):
    return {
        "type": "session-owner",
        "accountUuid": account,
        "organizationUuid": org,
        **({"via": via} if via else {}),
    }


FIRST = {"profile": "/p/first", "label": "first", "email": "first@x", "org_uuid": "o1"}
SECOND = {"profile": "/p/second", "label": "second", "email": "second@x", "org_uuid": "o2"}


class _IdleChild:
    def __init__(self, ticks):
        self.ticks = ticks

    def poll(self):
        self.ticks -= 1
        return None if self.ticks >= 0 else 0

    def wait(self):
        return 0


def _fallback_harness(monkeypatch, session_id, mode, ticks):
    """A supervised child on FIRST that polls `ticks` times, then exits."""
    launches = []
    handoffs = []
    polls = []

    class Child:
        pid = 4242

        def poll(self):
            polls.append(True)
            return None if len(polls) <= ticks else 0

        def wait(self):
            return 0

    monkeypatch.delenv("ACCOUNTS_FABLE_FALLBACK_MODEL", raising=False)
    monkeypatch.setattr(
        claude_router.accounts, "load_mode_snapshot", lambda: (mode, (1, 1))
    )
    monkeypatch.setattr(
        claude_router.subprocess,
        "Popen",
        lambda command, **kwargs: launches.append((command, kwargs)) or Child(),
    )
    monkeypatch.setattr(
        claude_router, "stop_for_handoff", lambda child, *_: handoffs.append(child) or []
    )
    monkeypatch.setattr(
        claude_router.accounts, "profile_fable_exhausted", lambda _l: False
    )
    _pin_test_harness(monkeypatch, session_id, [])
    # No account is worth leaving for.
    select = claude_router.accounts.select_profile
    monkeypatch.setattr(
        claude_router.accounts, "select_profile", lambda **kw: None if kw.get("depart_from") else select(**kw)
    )
    return launches, handoffs, polls


def test_fable_launch_carries_the_fallback_model_flag(monkeypatch):
    session_id = str(uuid.uuid4())
    launches, _handoffs, _polls = _fallback_harness(
        monkeypatch, session_id, {"mode": "fable", "label": None}, ticks=0
    )
    monkeypatch.setattr(claude_router, "read_router_state", lambda _p: {})

    assert claude_router.run_supervised([]) == 0

    command = launches[0][0]
    assert claude_router.option_value(command, "--model") == "fable"
    assert command[:3] == ["/real/claude", "--fallback-model", "opus"]
    assert command[-2:] == ["--model", "fable"]


def test_user_supplied_fallback_model_flag_is_kept(monkeypatch):
    session_id = str(uuid.uuid4())
    launches, _handoffs, _polls = _fallback_harness(
        monkeypatch, session_id, {"mode": "fable", "label": None}, ticks=0
    )
    monkeypatch.setattr(claude_router, "read_router_state", lambda _p: {})

    assert (
        claude_router.run_supervised(
            ["--fallback-model", "sonnet"]
        )
        == 0
    )

    command = launches[0][0]
    assert claude_router.option_value(command, "--model") == "fable"
    assert command.count("--fallback-model") == 1
    assert claude_router.option_value(command, "--fallback-model") == "sonnet"


def test_opus_launch_carries_no_fallback_model_flag(monkeypatch):
    session_id = str(uuid.uuid4())
    launches, _handoffs, _polls = _fallback_harness(
        monkeypatch, session_id, {"mode": "auto", "label": None}, ticks=0
    )
    monkeypatch.setattr(claude_router, "read_router_state", lambda _p: {})

    assert claude_router.run_supervised(["--model", "opus"]) == 0

    assert "--fallback-model" not in launches[0][0]


def test_fallback_model_env_override_reaches_the_flag(monkeypatch):
    session_id = str(uuid.uuid4())
    launches, _handoffs, _polls = _fallback_harness(
        monkeypatch, session_id, {"mode": "fable", "label": None}, ticks=0
    )
    monkeypatch.setenv("ACCOUNTS_FABLE_FALLBACK_MODEL", "sonnet")
    monkeypatch.setattr(claude_router, "read_router_state", lambda _p: {})

    assert claude_router.run_supervised([]) == 0

    assert claude_router.option_value(launches[0][0], "--fallback-model") == "sonnet"


@pytest.mark.parametrize(
    ("args", "rendered", "near_wall"),
    [([], "Opus 5", True), (["--model", "fable"], "Fable 5", False)],
)
def test_a_handoff_lands_on_the_account_the_departing_pick_chose(
    monkeypatch, args, rendered, near_wall
):
    # Under a route order the unforced pick can be a max account that buys too little
    # runway; the move goes where the pick for a session leaving its account says.
    session_id = str(uuid.uuid4())
    launches, handoffs, _polls = _fallback_harness(
        monkeypatch, session_id, {"mode": "auto", "label": None}, ticks=3
    )
    team = {"profile": "/p/team", "label": "team", "email": "team@x", "org_uuid": "o3"}
    monkeypatch.setattr(
        claude_router.accounts,
        "select_profile",
        lambda **kw: {"first": team}.get(kw["depart_from"]) if kw.get("depart_from") else (
            SECOND if kw.get("avoid_labels") else FIRST
        ),
    )
    monkeypatch.setattr(claude_router.accounts, "profile_near_wall", lambda label: near_wall)
    monkeypatch.setattr(
        claude_router,
        "read_router_state",
        lambda _p: {"session_id": session_id, "model": rendered},
    )

    assert claude_router.run_supervised(args) == 0

    assert [launch[1]["env"]["ACCOUNTS_ROUTED_LABEL"] for launch in launches] == [
        "first",
        "team",
    ]
    assert len(handoffs) == 1


@pytest.mark.parametrize(
    ("idle_s", "subagent_idle_s", "wanted", "shells", "workflows", "org", "moves"),
    [
        (7200, None, True, [], [], "o2", True),
        (7200, 600, True, [], [], "o2", False),
        (7200, None, False, [], [], "o2", False),
        (7200, None, True, [{"pid": 7, "task": "t", "output": "/o"}], [], "o2", False),
        (7200, None, True, [], [{"run_id": "r", "script_path": "/s"}], "o2", False),
        (7200, None, True, [], [], "o1", False),
    ],
    ids=["cold", "subagent-warm", "where-it-should-be", "shell-running", "workflow-in-flight", "no-copy"],
)
def test_a_session_idle_past_its_cache_moves_quietly_to_where_work_should_go(
    monkeypatch, tmp_path, idle_s, subagent_idle_s, wanted, shells, workflows, org, moves
):
    session_id = str(uuid.uuid4())
    launches, handoffs, _polls = _fallback_harness(
        monkeypatch, session_id, {"mode": "auto", "label": None}, ticks=3
    )
    transcript = tmp_path / f"{session_id}.jsonl"
    transcript.write_text(json.dumps(owned_by(org)) + "\n")
    os.utime(transcript, (time.time() - idle_s, time.time() - idle_s))
    monkeypatch.setattr(claude_router, "copy_session", lambda *_: "a-copy")
    if subagent_idle_s is not None:
        subagent = tmp_path / session_id / "subagents" / "agent.jsonl"
        subagent.parent.mkdir(parents=True)
        subagent.write_text("")
        os.utime(subagent, (time.time() - subagent_idle_s, time.time() - subagent_idle_s))
    monkeypatch.setattr(claude_router, "session_transcript_path", lambda _c: transcript)
    monkeypatch.setattr(
        claude_router.accounts,
        "select_profile",
        lambda **kw: {"first": SECOND}.get(kw["depart_from"]) if kw.get("depart_from") else FIRST,
    )
    monkeypatch.setattr(claude_router.accounts, "profile_near_wall", lambda _l: False)
    monkeypatch.setattr(claude_router.accounts, "rehome_wanted", lambda _l: wanted)
    monkeypatch.setattr(claude_router.accounts, "handoff_notice_enabled", lambda: True)
    monkeypatch.setattr(claude_router, "background_shells", lambda _pid: shells)
    monkeypatch.setattr(claude_router, "in_flight_workflows", lambda _s: workflows)
    monkeypatch.setattr(claude_router, "handoff_grace_s", lambda: 0.0)
    monkeypatch.setattr(
        claude_router, "read_router_state", lambda _p: {"session_id": session_id, "model": "Opus 5"}
    )

    assert claude_router.run_supervised([]) == 0

    labels = [launch[1]["env"]["ACCOUNTS_ROUTED_LABEL"] for launch in launches]
    assert labels == (["first", "second"] if moves else ["first"])
    if moves:
        # Resumed with no prompt: a notice would be the context rebuild the move otherwise never pays.
        assert launches[1][0][-2:] == ["--resume", "a-copy"]


def test_a_quiet_move_refused_once_is_looked_for_again_later(monkeypatch, tmp_path):
    session_id = str(uuid.uuid4())
    launches, _handoffs, _polls = _fallback_harness(
        monkeypatch, session_id, {"mode": "auto", "label": None}, ticks=4
    )
    transcript = tmp_path / f"{session_id}.jsonl"
    transcript.write_text(json.dumps(owned_by("o2")) + "\n")
    os.utime(transcript, (time.time() - 7200, time.time() - 7200))
    monkeypatch.setattr(claude_router, "session_transcript_path", lambda _c: transcript)
    monkeypatch.setattr(claude_router, "copy_session", lambda *_: "a-copy")
    clock = [1000.0]
    monkeypatch.setattr(claude_router.time, "monotonic", lambda: clock[0])
    asked = []

    def select(**kw):
        if not kw.get("depart_from"):
            return FIRST
        asked.append(clock[0])
        return {1: {**SECOND, "org_uuid": "o3"}, 2: SECOND}.get(len(asked))

    monkeypatch.setattr(claude_router.accounts, "select_profile", select)
    monkeypatch.setattr(claude_router.accounts, "profile_near_wall", lambda _l: False)
    monkeypatch.setattr(claude_router.accounts, "rehome_wanted", lambda _l: True)
    monkeypatch.setattr(claude_router, "background_shells", lambda _pid: [])
    monkeypatch.setattr(claude_router, "in_flight_workflows", lambda _s: [])
    monkeypatch.setattr(claude_router.time, "sleep", lambda _s: clock.__setitem__(0, clock[0] + 1000))
    monkeypatch.setattr(
        claude_router, "read_router_state", lambda _p: {"session_id": session_id, "model": "Opus 5"}
    )

    assert claude_router.run_supervised([]) == 0

    assert [launch[1]["env"]["ACCOUNTS_ROUTED_LABEL"] for launch in launches] == ["first", "second"]
    assert asked[:2] == [2000.0, 4000.0]


def test_board_polled_fable_exhaustion_on_the_current_account_keeps_the_child_running(
    monkeypatch,
):
    session_id = str(uuid.uuid4())
    launches, handoffs, _polls = _fallback_harness(
        monkeypatch, session_id, {"mode": "set", "label": "first"}, ticks=4
    )
    exhausted_checks = []
    monkeypatch.setattr(
        claude_router.accounts,
        "profile_fable_exhausted",
        lambda label: exhausted_checks.append(label) or True,
    )
    # The child never renders the fallback: idle, its statusline still says Fable.
    monkeypatch.setattr(
        claude_router,
        "read_router_state",
        lambda _p: {"session_id": session_id, "model": "Fable 5"},
    )

    assert claude_router.run_supervised(["--model", "fable"]) == 0

    assert len(launches) == 1
    assert handoffs == []
    # The child carries --fallback-model, so its fable wall is not the board's call.
    assert exhausted_checks == []


def test_transcript_fable_limit_on_the_current_account_keeps_the_child_running(
    monkeypatch, tmp_path
):
    session_id = str(uuid.uuid4())
    transcript = tmp_path / "session.jsonl"
    transcript.write_text("")
    launches, handoffs, _polls = _fallback_harness(
        monkeypatch, session_id, {"mode": "set", "label": "first"}, ticks=4
    )
    limited = []
    routes = []

    def launch(command, **kwargs):
        launches.append((command, kwargs))
        transcript.write_text(
            json.dumps(
                {
                    "type": "assistant",
                    "isApiErrorMessage": True,
                    "apiErrorStatus": 429,
                    "error": "rate_limit",
                    "message": {
                        "content": [
                            {
                                "type": "text",
                                "text": "You've reached your Fable 5 limit.",
                            }
                        ]
                    },
                }
            )
            + "\n"
        )
        return _IdleChild(4)

    monkeypatch.setattr(claude_router.subprocess, "Popen", launch)
    monkeypatch.setattr(
        claude_router, "session_transcript_path", lambda _c: transcript
    )
    monkeypatch.setattr(
        claude_router.accounts,
        "mark_fable_limit",
        lambda email, org_uuid: limited.append((email, org_uuid)),
    )
    monkeypatch.setattr(
        claude_router,
        "session_limit_route",
        lambda selected, family, kind, _pid: routes.append((family, kind))
        or (selected, "opus"),
    )
    monkeypatch.setattr(
        claude_router,
        "read_router_state",
        lambda _p: {"session_id": session_id, "model": "Fable 5"},
    )

    assert claude_router.run_supervised(["--model", "fable"]) == 0

    assert limited == [("first@example.com", "org-first")]
    assert routes == [("fable", "fable")]
    assert len(launches) == 1
    assert handoffs == []


def test_fable_limit_with_another_fable_account_still_restarts_onto_it(monkeypatch):
    session_id = str(uuid.uuid4())
    launches, handoffs, _polls = _fallback_harness(
        monkeypatch, session_id, {"mode": "set", "label": "first"}, ticks=4
    )
    monkeypatch.setattr(
        claude_router.subprocess,
        "Popen",
        lambda command, **kwargs: launches.append((command, kwargs))
        or _IdleChild(4 if len(launches) == 1 else 0),
    )
    monkeypatch.setattr(
        claude_router.accounts,
        "select_profile",
        lambda **kwargs: SECOND if kwargs.get("avoid_labels") else FIRST,
    )
    monkeypatch.setattr(
        claude_router,
        "read_router_state",
        lambda _p: {"session_id": session_id, "model": "Fable 5"},
    )

    assert claude_router.run_supervised(["--model", "fable"]) == 0

    assert len(handoffs) == 1
    assert [launch[1]["env"]["ACCOUNTS_ROUTED_LABEL"] for launch in launches] == [
        "first",
        "second",
    ]
    relaunch = launches[1][0]
    assert claude_router.option_value(relaunch, "--model") == "fable"
    assert claude_router.option_value(relaunch, "--fallback-model") == "opus"
    assert relaunch[-2:] == ["--session-id", session_id]


def test_router_applied_fallback_read_back_is_not_a_user_pin(monkeypatch):
    # Tick 1: exhausted, fallback applied in place. Tick 2: the idle child still
    # renders Fable. Tick 3: it has fallen back and renders Opus. Fable mode must
    # keep polling for a Fable account afterwards, which a user pin would stop.
    session_id = str(uuid.uuid4())
    launches, handoffs, polls = _fallback_harness(
        monkeypatch, session_id, {"mode": "fable", "label": None}, ticks=5
    )
    selections = []

    def select_profile(**kwargs):
        selections.append((len(polls), kwargs))
        if kwargs.get("require_fable") and len(polls) > 0:
            return None
        return FIRST

    monkeypatch.setattr(claude_router.accounts, "select_profile", select_profile)
    monkeypatch.setattr(
        claude_router.accounts, "profile_fable_exhausted", lambda _l: True
    )
    monkeypatch.setattr(
        claude_router,
        "read_router_state",
        lambda _p: {
            "session_id": session_id,
            "model": "Fable 5" if len(polls) < 3 else "Opus 4.5",
        },
    )

    assert claude_router.run_supervised([]) == 0

    assert len(launches) == 1
    assert handoffs == []
    recovery_polls = [
        tick for tick, kwargs in selections if tick >= 3 and kwargs.get("require_fable")
    ]
    assert recovery_polls


def _fallen_back_fable_session(monkeypatch, session_id, recovery, mode_snapshot=None):
    """Fable mode on FIRST; tick 1 exhausts fable and falls back in process,
    tick 2 renders the fallback, and `recovery` answers the Fable polls after."""
    launches, handoffs, polls = _fallback_harness(
        monkeypatch, session_id, {"mode": "fable", "label": None}, ticks=5
    )
    selections = []

    def select_profile(**kwargs):
        selections.append((len(polls), kwargs))
        if kwargs.get("depart_from"):
            return None
        if not kwargs.get("require_fable"):
            return FIRST
        return FIRST if len(polls) < 2 else recovery

    monkeypatch.setattr(claude_router.accounts, "select_profile", select_profile)
    if mode_snapshot is not None:
        monkeypatch.setattr(
            claude_router.accounts, "load_mode_snapshot", mode_snapshot
        )
    monkeypatch.setattr(
        claude_router.accounts, "profile_fable_exhausted", lambda _l: True
    )
    monkeypatch.setattr(
        claude_router,
        "read_router_state",
        lambda _p: {
            "session_id": session_id,
            "model": "Fable 5" if len(polls) < 2 else "Opus 4.5",
        },
    )
    return launches, handoffs, selections


def test_same_account_fable_reset_after_an_in_process_fallback_keeps_the_child_running(
    monkeypatch,
):
    session_id = str(uuid.uuid4())
    launches, handoffs, selections = _fallen_back_fable_session(
        monkeypatch, session_id, recovery=FIRST
    )

    assert claude_router.run_supervised([]) == 0

    assert [
        tick for tick, kwargs in selections if tick >= 2 and kwargs.get("require_fable")
    ]
    assert len(launches) == 1
    assert handoffs == []


def test_another_fable_account_freeing_after_an_in_process_fallback_restarts_onto_it(
    monkeypatch,
):
    session_id = str(uuid.uuid4())
    launches, handoffs, _selections = _fallen_back_fable_session(
        monkeypatch, session_id, recovery=SECOND
    )

    assert claude_router.run_supervised([]) == 0

    assert len(handoffs) == 1
    assert [launch[1]["env"]["ACCOUNTS_ROUTED_LABEL"] for launch in launches] == [
        "first",
        "second",
    ]
    relaunch = launches[1][0]
    assert claude_router.option_value(relaunch, "--model") == "fable"
    assert claude_router.option_value(relaunch, "--fallback-model") == "opus"


def test_reissued_fable_mode_on_the_fallen_back_account_keeps_the_child_running(
    monkeypatch,
):
    session_id = str(uuid.uuid4())
    generations = []

    def load_mode_snapshot():
        generations.append(True)
        # The launch snapshot and tick 1 share a generation; `accounts fable`
        # is re-issued before tick 2.
        generation = (1, 1) if len(generations) < 3 else (2, 2)
        return {"mode": "fable", "label": None}, generation

    launches, handoffs, _selections = _fallen_back_fable_session(
        monkeypatch, session_id, recovery=FIRST, mode_snapshot=load_mode_snapshot
    )

    assert claude_router.run_supervised([]) == 0

    assert len(launches) == 1
    assert handoffs == []


def test_a_fable_limit_and_the_rendered_fallback_in_one_tick_keep_the_child_running(
    monkeypatch, tmp_path
):
    # The child hits the fable wall and falls back by itself, so the tick that
    # first sees the transcript limit already renders Opus. Neither reading may
    # pin Opus: fable mode must still poll, and follow the child back to Fable.
    session_id = str(uuid.uuid4())
    transcript = tmp_path / "session.jsonl"
    transcript.write_text("")
    launches, handoffs, _polls = _fallback_harness(
        monkeypatch, session_id, {"mode": "fable", "label": None}, ticks=5
    )
    ticks = []
    selections = []

    def select_profile(**kwargs):
        selections.append((len(ticks), kwargs))
        return None if kwargs.get("depart_from") else FIRST

    def read_state(_path):
        ticks.append(True)
        model = "Opus 4.5" if len(ticks) < 4 else "Fable 5"
        return {"session_id": session_id, "model": model}

    def launch(command, **kwargs):
        launches.append((command, kwargs))
        transcript.write_text(
            json.dumps(
                {
                    "type": "assistant",
                    "isApiErrorMessage": True,
                    "apiErrorStatus": 429,
                    "error": "rate_limit",
                    "message": {
                        "content": [
                            {"type": "text", "text": "You've reached your Fable 5 limit."}
                        ]
                    },
                }
            )
            + "\n"
        )
        return _IdleChild(5)

    monkeypatch.setattr(claude_router.accounts, "select_profile", select_profile)
    monkeypatch.setattr(claude_router.subprocess, "Popen", launch)
    monkeypatch.setattr(claude_router, "session_transcript_path", lambda _c: transcript)
    monkeypatch.setattr(claude_router.accounts, "mark_fable_limit", lambda *_a: None)
    monkeypatch.setattr(
        claude_router.accounts, "profile_general_exhausted", lambda _l: False
    )
    monkeypatch.setattr(claude_router, "read_router_state", read_state)

    assert claude_router.run_supervised([]) == 0

    assert len(launches) == 1
    assert handoffs == []
    # Fable mode keeps polling while the child still renders the fallback.
    assert [
        tick for tick, kwargs in selections if tick in (2, 3) and kwargs.get("require_fable")
    ]


def test_a_rendered_sonnet_in_a_fable_child_still_pins(monkeypatch):
    session_id = str(uuid.uuid4())
    launches, handoffs, polls = _fallback_harness(
        monkeypatch, session_id, {"mode": "fable", "label": None}, ticks=4
    )
    selections = []

    def select_profile(**kwargs):
        selections.append((len(polls), kwargs))
        return SECOND if len(polls) > 0 and kwargs.get("require_fable") else FIRST

    monkeypatch.setattr(claude_router.accounts, "select_profile", select_profile)
    monkeypatch.setattr(
        claude_router,
        "read_router_state",
        lambda _p: {"session_id": session_id, "model": "Sonnet 4.5"},
    )

    assert claude_router.run_supervised([]) == 0

    assert len(launches) == 1
    assert handoffs == []
    assert not [tick for tick, kwargs in selections if tick > 0 and kwargs.get("require_fable")]


THIRD = {"profile": "/p/third", "label": "third", "email": "third@x", "org_uuid": "o3"}


def _mode_schedule(polls, schedule):
    """The mode snapshot each tick: the last (from_tick, mode, generation) reached."""

    def load_mode_snapshot():
        reached = [entry for entry in schedule if len(polls) >= entry[0]]
        return reached[-1][1], reached[-1][2]

    return load_mode_snapshot


def _launched_on(launches):
    profiles = {p["profile"]: p["label"] for p in (FIRST, SECOND, THIRD)}
    return [
        (
            profiles[kwargs["env"]["CLAUDE_CONFIG_DIR"]],
            claude_router.option_value(command, "--model"),
        )
        for command, kwargs in launches
    ]


def test_a_mode_change_crossed_in_process_is_not_restarted_when_the_ranking_drifts(
    monkeypatch,
):
    session_id = str(uuid.uuid4())
    before = {"mode": "set", "label": "first"}
    launches, handoffs, polls = _fallback_harness(monkeypatch, session_id, before, ticks=6)
    monkeypatch.setattr(
        claude_router.accounts,
        "load_mode_snapshot",
        _mode_schedule(polls, [(0, before, (1, 1)), (2, {"mode": "set", "label": "second"}, (2, 2))]),
    )
    # Fable is spent everywhere; the best general account changes after the fallback.
    monkeypatch.setattr(
        claude_router.accounts,
        "select_profile",
        lambda **kw: None
        if kw.get("require_fable") and polls
        else (SECOND if len(polls) >= 4 else FIRST),
    )
    # An idle child still shows the fable it launched on.
    monkeypatch.setattr(
        claude_router,
        "read_router_state",
        lambda _p: {"session_id": session_id, "model": "Fable 5"},
    )

    assert claude_router.run_supervised(["--model", "fable"]) == 0

    assert len(launches) == 1
    assert handoffs == []


def test_a_change_to_auto_leaves_a_running_session_on_its_account(monkeypatch):
    session_id = str(uuid.uuid4())
    before = {"mode": "set", "label": "first"}
    launches, handoffs, polls = _fallback_harness(monkeypatch, session_id, before, ticks=6)
    monkeypatch.setattr(
        claude_router.accounts,
        "load_mode_snapshot",
        _mode_schedule(polls, [(0, before, (1, 1)), (2, {"mode": "auto"}, (2, 2))]),
    )
    # New work would go to another account.
    monkeypatch.setattr(
        claude_router.accounts,
        "select_profile",
        lambda **kw: None if kw.get("depart_from") else SECOND if polls else FIRST,
    )
    monkeypatch.setattr(
        claude_router, "read_router_state", lambda _p: {"session_id": session_id, "model": "Opus 5"}
    )

    assert claude_router.run_supervised([]) == 0

    assert (_launched_on(launches), handoffs) == ([("first", None)], [])


def test_a_wall_during_a_planned_move_that_waits_stands_in_for_it(monkeypatch):
    session_id = str(uuid.uuid4())
    before = {"mode": "set", "label": "first"}
    launches, handoffs, polls = _fallback_harness(monkeypatch, session_id, before, ticks=12)
    monkeypatch.setattr(
        claude_router.accounts,
        "load_mode_snapshot",
        _mode_schedule(polls, [(0, before, (1, 1)), (2, {"mode": "set", "label": "second"}, (2, 2))]),
    )

    def select_profile(**kwargs):
        if not polls:
            return FIRST
        if "first" in (kwargs.get("avoid_labels") or ()):
            return SECOND
        # The board shifts right after the wall's move.
        return SECOND if len(polls) < 5 else THIRD

    monkeypatch.setattr(claude_router.accounts, "select_profile", select_profile)
    monkeypatch.setattr(claude_router.accounts, "hard_session_limit_enabled", lambda: True)
    monkeypatch.setattr(
        claude_router.accounts,
        "profile_session_limit_reached",
        lambda label: label == "first" and len(polls) >= 4,
    )
    monkeypatch.setattr(
        claude_router,
        "in_flight_workflows",
        lambda _s: [{"run_id": "wf_x", "script_path": "/w/x.js"}] if len(polls) < 8 else [],
    )
    monkeypatch.setattr(claude_router, "write_router_state", lambda *_a: None)
    monkeypatch.setenv("ACCOUNTS_HANDOFF_GRACE_S", "600")
    monkeypatch.setattr(
        claude_router,
        "read_router_state",
        lambda _p: {"session_id": session_id, "model": "Opus 4.5"},
    )

    assert claude_router.run_supervised([]) == 0

    assert [label for label, _model in _launched_on(launches)] == ["first", "second"]


def test_a_wall_after_a_waiting_move_was_called_off_does_not_bring_it_back(monkeypatch):
    session_id = str(uuid.uuid4())
    before = {"mode": "set", "label": "first"}
    launches, handoffs, polls = _fallback_harness(monkeypatch, session_id, before, ticks=12)
    # `set second` plans a move that waits; `set first` then calls it off.
    monkeypatch.setattr(
        claude_router.accounts,
        "load_mode_snapshot",
        _mode_schedule(
            polls,
            [(0, before, (1, 1)), (2, {"mode": "set", "label": "second"}, (2, 2)), (4, before, (3, 3))],
        ),
    )

    def select_profile(**kwargs):
        if not polls:
            return FIRST
        if "first" in (kwargs.get("avoid_labels") or ()):
            return SECOND
        return SECOND if len(polls) < 4 else FIRST

    monkeypatch.setattr(claude_router.accounts, "select_profile", select_profile)
    monkeypatch.setattr(claude_router.accounts, "hard_session_limit_enabled", lambda: True)
    monkeypatch.setattr(
        claude_router.accounts,
        "profile_session_limit_reached",
        lambda label: label == "first" and len(polls) >= 6,
    )
    monkeypatch.setattr(
        claude_router,
        "in_flight_workflows",
        lambda _s: [{"run_id": "wf_x", "script_path": "/w/x.js"}] if len(polls) < 8 else [],
    )
    monkeypatch.setattr(claude_router, "write_router_state", lambda *_a: None)
    monkeypatch.setenv("ACCOUNTS_HANDOFF_GRACE_S", "600")
    monkeypatch.setattr(
        claude_router,
        "read_router_state",
        lambda _p: {"session_id": session_id, "model": "Opus 4.5"},
    )

    assert claude_router.run_supervised([]) == 0

    assert [label for label, _model in _launched_on(launches)] == ["first", "second"]


def test_a_move_asked_for_again_after_it_was_called_off_gets_its_own_wait(monkeypatch):
    session_id = str(uuid.uuid4())
    first, second = {"mode": "set", "label": "first"}, {"mode": "set", "label": "second"}
    _launches, _handoffs, polls = _fallback_harness(monkeypatch, session_id, first, ticks=12)
    monkeypatch.setattr(
        claude_router.accounts,
        "load_mode_snapshot",
        _mode_schedule(polls, [(0, first, (1, 1)), (2, second, (2, 2)), (5, first, (3, 3)), (7, second, (4, 4))]),
    )
    monkeypatch.setattr(
        claude_router.accounts,
        "select_profile",
        lambda **_kw: SECOND if 2 <= len(polls) < 5 or len(polls) >= 7 else FIRST,
    )
    monkeypatch.setattr(claude_router, "in_flight_workflows", lambda _s: [{"run_id": "wf_x", "script_path": "/w/x.js"}])
    waits = []
    monkeypatch.setattr(
        claude_router,
        "write_router_state",
        lambda _path, state: waits.append(state["pending_handoff"]["since"]) if "pending_handoff" in state else None,
    )
    monkeypatch.setenv("ACCOUNTS_HANDOFF_GRACE_S", "600")
    monkeypatch.setattr(
        claude_router,
        "read_router_state",
        lambda _p: {"session_id": session_id, "model": "Opus 4.5"},
    )

    claude_router.run_supervised([])

    assert (len(waits) > 2, len(set(waits))) == (True, 2)


def test_a_mode_generation_that_comes_back_to_an_earlier_value_is_planned_afresh(
    monkeypatch,
):
    session_id = str(uuid.uuid4())
    fable = {"mode": "fable"}
    launches, handoffs, polls = _fallback_harness(monkeypatch, session_id, fable, ticks=10)
    # A pane pin is set and then cleared, which brings back the launch generation.
    monkeypatch.setattr(
        claude_router.accounts,
        "load_mode_snapshot",
        _mode_schedule(
            polls,
            [
                (0, fable, (5, None)),
                (2, {"mode": "set", "label": "second", "policy_scope": "pane"}, (5, (9, 9))),
                (6, fable, (5, None)),
            ],
        ),
    )
    monkeypatch.setattr(
        claude_router.accounts, "select_profile", lambda **_kw: FIRST if not polls else SECOND
    )
    monkeypatch.setattr(claude_router, "write_router_state", lambda *_a: None)
    monkeypatch.setattr(
        claude_router,
        "read_router_state",
        lambda _p: {"session_id": session_id, "model": "Sonnet 4.5"},
    )

    assert claude_router.run_supervised(["--model", "sonnet"]) == 0

    assert _launched_on(launches) == [
        ("first", "sonnet"),
        ("second", "sonnet"),
        ("second", "fable"),
    ]


def test_a_model_switch_made_while_a_fable_move_is_pending_wins_over_the_move(monkeypatch):
    session_id = str(uuid.uuid4())
    before = {"mode": "auto", "policy_scope": "pane"}
    launches, handoffs, polls = _fallback_harness(monkeypatch, session_id, before, ticks=10)
    monkeypatch.setattr(
        claude_router.accounts,
        "load_mode_snapshot",
        _mode_schedule(polls, [(0, before, (1, 1)), (2, {"mode": "fable"}, (2, 2))]),
    )
    # No account can take the fable move until after the user's /model switch.
    monkeypatch.setattr(
        claude_router.accounts,
        "select_profile",
        lambda **_kw: FIRST if not polls or len(polls) >= 6 else None,
    )
    monkeypatch.setattr(claude_router, "write_router_state", lambda *_a: None)
    monkeypatch.setattr(
        claude_router,
        "read_router_state",
        lambda _p: {
            "session_id": session_id,
            "model": "Opus 4.5" if len(polls) < 4 else "Sonnet 4.5",
        },
    )

    assert claude_router.run_supervised([]) == 0

    assert len(launches) == 1
    assert handoffs == []


def test_a_child_that_moved_onto_fable_crosses_the_fable_wall_in_process(monkeypatch):
    # Launched on opus, switched to fable in session. The account's fable is
    # spent and it is the only one, so the move to opus must not restart.
    session_id = str(uuid.uuid4())
    launches, handoffs, _polls = _fallback_harness(
        monkeypatch, session_id, {"mode": "auto", "label": None}, ticks=4
    )
    monkeypatch.setattr(
        claude_router.accounts, "profile_fable_exhausted", lambda _l: True
    )
    monkeypatch.setattr(
        claude_router,
        "read_router_state",
        lambda _p: {"session_id": session_id, "model": "Fable 5"},
    )

    assert claude_router.run_supervised(["--model", "opus"]) == 0

    assert len(launches) == 1
    assert handoffs == []


def test_a_general_child_that_never_reached_fable_routes_its_wall_as_general(
    monkeypatch, tmp_path
):
    session_id = str(uuid.uuid4())
    transcript = tmp_path / "session.jsonl"
    launches, handoffs, _polls = _fallback_harness(
        monkeypatch, session_id, {"mode": "set", "label": "first"}, ticks=4
    )
    routes = []

    def launch(command, **kwargs):
        launches.append((command, kwargs))
        transcript.write_text(
            json.dumps(
                {
                    "type": "assistant",
                    "isApiErrorMessage": True,
                    "apiErrorStatus": 429,
                    "error": "rate_limit",
                    "message": {
                        "content": [
                            {
                                "type": "text",
                                "text": "You've hit your session limit",
                            }
                        ]
                    },
                }
            )
            + "\n"
        )
        return _IdleChild(4)

    monkeypatch.setattr(claude_router.subprocess, "Popen", launch)
    monkeypatch.setattr(
        claude_router, "session_transcript_path", lambda _c: transcript
    )
    monkeypatch.setattr(
        claude_router.accounts, "mark_session_limit", lambda *_a: None
    )
    monkeypatch.setattr(
        claude_router,
        "session_limit_route",
        lambda _selected, family, kind, _pid: routes.append((family, kind))
        or None,
    )
    monkeypatch.setattr(
        claude_router,
        "read_router_state",
        lambda _p: {"session_id": session_id, "model": "Opus 4.5"},
    )

    assert claude_router.run_supervised(["--model", "opus"]) == 0

    assert routes and set(routes) == {("general", "session")}
    assert handoffs == []


def test_fable_mode_does_not_hand_a_session_back_to_the_wall_it_just_left(tmp_path):
    # "spent" is past DEPART_PCT but under the hard wall, so departure moves the
    # session while the Fable pick still ranks it first; "fresh" declines Fable.
    home = tmp_path / "home"
    claude_dir = home / ".claude"
    accounts_dir = home / ".accounts"
    claude_dir.mkdir(parents=True)
    accounts_dir.mkdir()
    (home / ".claude.json").write_text('{"hasCompletedOnboarding":true}')
    (claude_dir / "settings.json").write_text('{"model":"opus"}')
    (accounts_dir / "blobs.json").write_text(
        json.dumps(
            {
                "version": 1,
                "accounts": {
                    label: {
                        "blob": _blob(label),
                        "email": f"{label}@example.com",
                        "org_uuid": f"org-{label}",
                    }
                    for label in ("spent", "fresh")
                },
            }
        )
    )
    (accounts_dir / "mode.json").write_text('{"mode":"fable","label":null}')
    (claude_dir / "account-resets.json").write_text(
        json.dumps(
            {
                "spent@example.com|org-spent": {
                    "five_hour_pct": 92,
                    "seven_day_pct": 30,
                    "fable_pct": 57,
                    "last_seen": time.time(),
                },
                "fresh@example.com|org-fresh": {
                    "five_hour_pct": 20,
                    "seven_day_pct": 20,
                    "fable_pct": 96,
                    "last_seen": time.time(),
                },
            }
        )
    )
    log_path = tmp_path / "launches.jsonl"
    fake_claude = tmp_path / "fake-claude"
    fake_claude.write_text(
        "#!/usr/bin/env python3\n"
        "import json, os, signal, sys, time\n"
        "from pathlib import Path\n"
        "args = sys.argv[1:]\n"
        "sid = None\n"
        "for flag in ('--session-id', '--resume'):\n"
        "    if flag in args:\n"
        "        sid = args[args.index(flag) + 1]\n"
        "model = args[args.index('--model') + 1] if '--model' in args else None\n"
        "label = os.environ['ACCOUNTS_ROUTED_LABEL']\n"
        "log = Path(os.environ['ROUTER_TEST_LOG'])\n"
        "with log.open('a') as f:\n"
        "    f.write(json.dumps({'label': label, 'model': model}) + '\\n')\n"
        "rendered = 'Opus' if (model == 'fable' and label == 'fresh') else 'Fable'\n"
        "Path(os.environ['ACCOUNTS_ROUTER_STATE']).write_text(\n"
        "    json.dumps({'session_id': sid, 'model': rendered, 'effort': 'high'})\n"
        ")\n"
        # A supervisor deciding a handoff never re-checks the child, so an
        # unbounded loop has to be cut from here for the sequence to be read.
        "if len(log.read_text().splitlines()) >= 4:\n"
        "    os.kill(os.getppid(), signal.SIGTERM)\n"
        "    sys.exit(0)\n"
        "time.sleep(0.5)\n"
    )
    fake_claude.chmod(0o755)
    env = os.environ.copy()
    env.pop("ACCOUNTS_PIN", None)
    env.update(
        {
            "HOME": str(home),
            "CLAUDE_REAL_BIN": str(fake_claude),
            "ACCOUNTS_ROUTER_INTERVAL": "0.2",
            "ACCOUNTS_HARD_SESSION_LIMIT": "1",
            "ROUTER_TEST_LOG": str(log_path),
            "PYTHONPATH": str(REPO / "bin"),
        }
    )
    process = subprocess.Popen(
        [sys.executable, str(REPO / "bin" / "claude-router.py")],
        cwd=tmp_path,
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )

    process.wait(timeout=30)
    launches = [json.loads(line) for line in log_path.read_text().splitlines()]

    assert [launch["label"] for launch in launches] == ["spent", "fresh"]


class TestHandoffNotice:
    def test_a_relaunch_carries_the_notice_as_its_last_argument(self, tmp_path, monkeypatch):
        transcript = tmp_path / "session.jsonl"
        transcript.write_text('{"type":"user"}\n')
        monkeypatch.setattr(claude_router, "session_transcript_path", lambda _s: transcript)

        args = claude_router.handoff_session_args(
            ["--model", "opus"], "sid-1", notice="moved"
        )

        assert args[-3:] == ["--resume", "sid-1", "moved"]

    def test_a_relaunch_with_nothing_to_resume_carries_no_notice(self, monkeypatch):
        monkeypatch.setattr(claude_router, "session_transcript_path", lambda _s: None)

        args = claude_router.handoff_session_args(
            ["--model", "opus"], "sid-1", notice="moved"
        )

        assert args == ["--model", "opus", "--session-id", "sid-1"]

    def test_a_relaunch_that_resumes_a_transcript_drops_the_prompt_it_was_launched_with(
        self, tmp_path, monkeypatch
    ):
        transcript = tmp_path / "session.jsonl"
        transcript.write_text('{"type":"user"}\n')
        monkeypatch.setattr(claude_router, "session_transcript_path", lambda _s: transcript)

        args = claude_router.handoff_session_args(
            ["--dangerously-skip-permissions", "the original brief"], "sid-1"
        )

        assert args == ["--dangerously-skip-permissions", "--resume", "sid-1"]

    def test_the_notice_is_the_only_positional_a_relaunch_carries(
        self, tmp_path, monkeypatch
    ):
        transcript = tmp_path / "session.jsonl"
        transcript.write_text('{"type":"user"}\n')
        monkeypatch.setattr(claude_router, "session_transcript_path", lambda _s: transcript)

        args = claude_router.handoff_session_args(
            ["--dangerously-skip-permissions", "the original brief"],
            "sid-1",
            notice="moved",
        )

        assert args == [
            "--dangerously-skip-permissions",
            "--resume",
            "sid-1",
            "moved",
        ]

    def test_the_notice_names_the_wall_that_moved_the_session(self):
        reasons = [
            claude_router.handoff_notice("a", "b", kind)
            for kind in ("session", "fable", None)
        ]

        assert [text.split("(")[1].split(")")[0] for text in reasons] == [
            "session limit",
            "fable limit",
            "routing change",
        ]


class TestHandoffBrief:
    def test_a_brief_is_read_once_and_removed(self, tmp_path, monkeypatch):
        monkeypatch.setattr(claude_router.accounts, "HANDOFF_BRIEFS_PATH", tmp_path)
        (tmp_path / "sid-1.json").write_text('{"prompt": "resume the loop", "model": "fable"}')

        first = claude_router.take_handoff_brief("sid-1")
        second = claude_router.take_handoff_brief("sid-1")

        assert (first, second) == (("resume the loop", "fable"), (None, None))

    def test_the_brief_follows_the_notice_in_one_message(self):
        assert claude_router.relaunch_message("moved", "resume the loop") == "moved resume the loop"


def test_a_set_switch_relaunches_with_the_sessions_brief_and_model(tmp_path):
    home = tmp_path / "home"
    claude_dir = home / ".claude"
    accounts_dir = home / ".accounts"
    claude_dir.mkdir(parents=True)
    accounts_dir.mkdir()
    (home / ".claude.json").write_text('{"hasCompletedOnboarding":true}')
    (claude_dir / "settings.json").write_text('{"model":"opus"}')
    (accounts_dir / "blobs.json").write_text(
        json.dumps(
            {
                "version": 1,
                "accounts": {
                    label: {
                        "blob": _blob(label),
                        "email": f"{label}@example.com",
                        "org_uuid": f"org-{label}",
                    }
                    for label in ("first", "second")
                },
            }
        )
    )
    (accounts_dir / "mode.json").write_text(
        '{"version":2,"mode":"set","label":"first","global_generation":1}'
    )
    (claude_dir / "account-resets.json").write_text(
        json.dumps(
            {
                f"{label}@example.com|org-{label}": {
                    "five_hour_pct": 10,
                    "seven_day_pct": 10,
                    "fable_pct": 10,
                    "last_seen": time.time(),
                }
                for label in ("first", "second")
            }
        )
    )
    log_path = tmp_path / "launches.jsonl"
    fake_claude = tmp_path / "fake-claude"
    fake_claude.write_text(
        "#!/usr/bin/env python3\n"
        + _SWAP_MODE
        + "import json, os, signal, sys, time\n"
        "from pathlib import Path\n"
        "args = sys.argv[1:]\n"
        "sid = next(args[args.index(f) + 1] for f in ('--session-id', '--resume') if f in args)\n"
        "model = args[args.index('--model') + 1] if '--model' in args else None\n"
        "home = Path(os.environ['HOME'])\n"
        "log = Path(os.environ['ROUTER_TEST_LOG'])\n"
        "with log.open('a') as f:\n"
        "    f.write(json.dumps({'label': os.environ['ACCOUNTS_ROUTED_LABEL'], 'model': model, 'last': args[-1]}) + '\\n')\n"
        "Path(os.environ['ACCOUNTS_ROUTER_STATE']).write_text(\n"
        "    json.dumps({'session_id': sid, 'model': 'Opus', 'effort': 'high'})\n"
        ")\n"
        "if len(log.read_text().splitlines()) >= 2:\n"
        "    os.kill(os.getppid(), signal.SIGTERM)\n"
        "    sys.exit(0)\n"
        "transcript = home / '.claude' / 'projects' / 'p' / f'{sid}.jsonl'\n"
        "transcript.parent.mkdir(parents=True, exist_ok=True)\n"
        "transcript.write_text('{\"type\":\"user\"}\\n')\n"
        "briefs = home / '.accounts' / 'handoff-briefs'\n"
        "briefs.mkdir(parents=True, exist_ok=True)\n"
        "(briefs / f'{sid}.json').write_text(json.dumps({'prompt': 'resume the loop', 'model': 'fable'}))\n"
        "swap_mode(\n"
        "    json.dumps({'version': 2, 'mode': 'set', 'label': 'second', 'global_generation': 2})\n"
        ")\n"
        "time.sleep(20)\n"
    )
    fake_claude.chmod(0o755)
    env = os.environ.copy()
    env.pop("ACCOUNTS_PIN", None)
    env.update(
        {
            "HOME": str(home),
            "CLAUDE_REAL_BIN": str(fake_claude),
            "ACCOUNTS_ROUTER_INTERVAL": "0.2",
            "ROUTER_TEST_LOG": str(log_path),
            "PYTHONPATH": str(REPO / "bin"),
        }
    )
    process = subprocess.Popen(
        [sys.executable, str(REPO / "bin" / "claude-router.py")],
        cwd=tmp_path,
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )

    process.wait(timeout=30)
    launches = [json.loads(line) for line in log_path.read_text().splitlines()]

    assert [(launch["label"], launch["model"]) for launch in launches] == [
        ("first", None),
        ("second", "fable"),
    ]
    assert launches[1]["last"] == "resume the loop"


class TestInFlightWorkflows:
    def test_a_launch_is_read_from_the_transcript_with_its_script(self, tmp_path):
        transcript = tmp_path / "sid-1.jsonl"
        transcript.write_text(
            json.dumps({"message": {"content": [
                {"type": "tool_use", "id": "t1", "name": "Workflow", "input": {"script": "…"}}]}})
            + "\n"
            + json.dumps({"message": {"content": [
                {"type": "tool_result", "tool_use_id": "t1",
                 "content": "Workflow launched.\nScript file: /w/a.js\nRun ID: wf_one\n"}]}})
            + "\n"
        )

        assert claude_router.workflow_launches(transcript) == [
            {"run_id": "wf_one", "script_path": "/w/a.js"}
        ]

    def test_the_hint_names_each_run_and_its_script(self):
        hint = claude_router.resume_hint([{"run_id": "wf_one", "script_path": "/w/a.js"}])

        assert hint == (
            " Workflows in flight when it stopped: wf_one (script /w/a.js)."
            " Resume each with Workflow({scriptPath, resumeFromRunId}); agents that finished replay from cache."
        )


def _two_account_home(tmp_path):
    home = tmp_path / "home"
    claude_dir = home / ".claude"
    accounts_dir = home / ".accounts"
    claude_dir.mkdir(parents=True)
    accounts_dir.mkdir()
    (home / ".claude.json").write_text('{"hasCompletedOnboarding":true}')
    (claude_dir / "settings.json").write_text('{"model":"opus"}')
    (accounts_dir / "blobs.json").write_text(
        json.dumps(
            {
                "version": 1,
                "accounts": {
                    label: {
                        "blob": _blob(label),
                        "email": f"{label}@example.com",
                        "org_uuid": f"org-{label}",
                    }
                    for label in ("first", "second")
                },
            }
        )
    )
    (accounts_dir / "mode.json").write_text(
        '{"version":2,"mode":"set","label":"first","global_generation":1}'
    )
    (claude_dir / "account-resets.json").write_text(
        json.dumps(
            {
                f"{label}@example.com|org-{label}": {
                    "five_hour_pct": 10,
                    "seven_day_pct": 10,
                    "fable_pct": 10,
                    "last_seen": time.time(),
                }
                for label in ("first", "second")
            }
        )
    )
    return home


# The first launch leaves one workflow in flight, switches the mode to `set second`
# or `fable` (or forgets its account), and finishes the workflow after a pause; the log
# records when each launch and the finish happened.
_IN_FLIGHT_FAKE_CLAUDE = (
    "#!/usr/bin/env python3\n"
    + _SWAP_MODE
    + "import json, os, signal, sys, time\n"
    "from pathlib import Path\n"
    "args = sys.argv[1:]\n"
    "sid = next(args[args.index(f) + 1] for f in ('--session-id', '--resume') if f in args)\n"
    "home = Path(os.environ['HOME'])\n"
    "log = Path(os.environ['ROUTER_TEST_LOG'])\n"
    "with log.open('a') as f:\n"
    "    f.write(json.dumps({'event': 'launch', 'label': os.environ['ACCOUNTS_ROUTED_LABEL'], 'last': args[-1], 't': time.time()}) + '\\n')\n"
    "Path(os.environ['ACCOUNTS_ROUTER_STATE']).write_text(\n"
    "    json.dumps({'session_id': sid, 'model': 'Fable' if 'fable' in args else 'Opus', 'effort': 'high'})\n"
    ")\n"
    "launches = sum(1 for l in log.read_text().splitlines() if 'launch' in l)\n"
    "if launches == 2 and os.environ.get('ROUTER_TEST_FABLE'):\n"
    "    # The board now favors the account just left; a move already made stays made.\n"
    "    resets = home / '.claude' / 'account-resets.json'\n"
    "    usage = json.loads(resets.read_text())\n"
    "    usage['first@example.com|org-first'].update(fable_pct=10, last_seen=time.time())\n"
    "    usage['second@example.com|org-second'].update(fable_pct=40, last_seen=time.time())\n"
    "    resets.write_text(json.dumps(usage))\n"
    "    time.sleep(2)\n"
    "if launches >= 2:\n"
    "    os.kill(os.getppid(), signal.SIGTERM)\n"
    "    sys.exit(0)\n"
    "project = home / '.claude' / 'projects' / 'p'\n"
    "session = project / sid\n"
    "(session / 'subagents' / 'workflows' / 'wf_one').mkdir(parents=True, exist_ok=True)\n"
    "(session / 'workflows').mkdir(parents=True, exist_ok=True)\n"
    "(project / f'{sid}.jsonl').write_text(json.dumps({'message': {'content': [\n"
    "    {'type': 'tool_use', 'id': 't1', 'name': 'Workflow', 'input': {'scriptPath': '/w/one.js'}}]}}) + '\\n'\n"
    "    + json.dumps({'message': {'content': [{'type': 'tool_result', 'tool_use_id': 't1',\n"
    "    'content': 'Script file: /w/one.js\\nRun ID: wf_one'}]}}) + '\\n')\n"
    "if os.environ.get('ROUTER_TEST_FORGET'):\n"
    "    blobs = json.loads((home / '.accounts' / 'blobs.json').read_text())\n"
    "    del blobs['accounts']['first']\n"
    "    (home / '.accounts' / 'blobs.json').write_text(json.dumps(blobs))\n"
    "    swap_mode(\n"
    "        json.dumps({'version': 2, 'mode': 'auto', 'global_generation': 2})\n"
    "    )\n"
    "elif os.environ.get('ROUTER_TEST_PACED'):\n"
    "    # The paced accounts' budget for the day is spent: 5 points shared, 5 burned.\n"
    "    import fnmatch\n"
    "    from datetime import datetime, timezone\n"
    "    pattern = os.environ['ROUTER_TEST_PACED']\n"
    "    (home / '.claude' / 'statusline.conf').write_text(f'ACCOUNTS_PACED=\"{pattern}\"\\n')\n"
    "    window = {'from': time.time(), 'start_pct': 5.0, 'last_pct': 5.0, 'resets_at': time.time() + 3 * 86400, 'share': 5.0}\n"
    "    (home / '.accounts' / 'pacing.json').write_text(json.dumps({'version': 1,\n"
    "        'day': datetime.now(timezone.utc).date().isoformat(),\n"
    "        'accounts': {l: [window] for l in ('first', 'second') if fnmatch.fnmatchcase(l, pattern)}}))\n"
    "elif os.environ.get('ROUTER_TEST_FABLE'):\n"
    "    # More of its Fable week used than second's, so fable mode picks second.\n"
    "    resets = home / '.claude' / 'account-resets.json'\n"
    "    usage = json.loads(resets.read_text())\n"
    "    usage['first@example.com|org-first'].update(fable_pct=40, last_seen=time.time())\n"
    "    resets.write_text(json.dumps(usage))\n"
    "    swap_mode(\n"
    "        json.dumps({'version': 2, 'mode': 'fable', 'global_generation': 2})\n"
    "    )\n"
    "else:\n"
    "    swap_mode(\n"
    "        json.dumps({'version': 2, 'mode': 'set', 'label': 'second', 'global_generation': 2})\n"
    "    )\n"
    "time.sleep(float(os.environ['ROUTER_TEST_FINISH_AFTER']))\n"
    "(session / 'workflows' / 'wf_one.json').write_text('{}')\n"
    "with log.open('a') as f:\n"
    "    f.write(json.dumps({'event': 'finished', 't': time.time()}) + '\\n')\n"
    "time.sleep(float(os.environ.get('ROUTER_TEST_LINGER', '20')))\n"
)


def _run_router_with_in_flight_workflow(
    tmp_path, *, grace: str, finish_after: str, forget: bool = False, fable: bool = False
):
    home = _two_account_home(tmp_path)
    log_path = tmp_path / "launches.jsonl"
    fake_claude = tmp_path / "fake-claude"
    fake_claude.write_text(_IN_FLIGHT_FAKE_CLAUDE)
    fake_claude.chmod(0o755)
    env = os.environ.copy()
    env.pop("ACCOUNTS_PIN", None)
    env.update(
        {
            "HOME": str(home),
            "CLAUDE_REAL_BIN": str(fake_claude),
            "ACCOUNTS_ROUTER_INTERVAL": "0.2",
            "ACCOUNTS_HANDOFF_GRACE_S": grace,
            "ACCOUNTS_HANDOFF_NOTICE": "1",
            "ROUTER_TEST_LOG": str(log_path),
            "ROUTER_TEST_FINISH_AFTER": finish_after,
            "ROUTER_TEST_FORGET": "1" if forget else "",
            "ROUTER_TEST_FABLE": "1" if fable else "",
            "PYTHONPATH": str(REPO / "bin"),
        }
    )
    process = subprocess.Popen(
        [sys.executable, str(REPO / "bin" / "claude-router.py")],
        cwd=tmp_path,
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    process.wait(timeout=30)
    return [json.loads(line) for line in log_path.read_text().splitlines()]


def _run_paced_router(tmp_path):
    """An auto session on `first`, its account's day spent once launched, with a Workflow in
    flight for 2s and `second` free to take it."""
    home = _two_account_home(tmp_path)
    (home / ".accounts" / "mode.json").write_text(
        json.dumps({"version": 2, "mode": "auto", "label": "first", "global_generation": 1})
    )
    reset = datetime.fromtimestamp(time.time() + 3 * 86400, tz=timezone.utc).isoformat()
    (home / ".claude" / "account-resets.json").write_text(
        json.dumps(
            {
                f"{label}@example.com|org-{label}": {
                    "five_hour_pct": 10,
                    "seven_day_pct": 10,
                    "seven_day_reset": reset,
                    "fable_pct": 10,
                    "last_seen": time.time(),
                }
                for label in ("first", "second")
            }
        )
    )
    log_path = tmp_path / "launches.jsonl"
    fake_claude = tmp_path / "fake-claude"
    fake_claude.write_text(_IN_FLIGHT_FAKE_CLAUDE)
    fake_claude.chmod(0o755)
    env = os.environ.copy()
    env.pop("ACCOUNTS_PIN", None)
    env.update(
        {
            "HOME": str(home),
            "CLAUDE_REAL_BIN": str(fake_claude),
            "ACCOUNTS_ROUTER_INTERVAL": "0.2",
            "ACCOUNTS_HANDOFF_GRACE_S": "0",
            "ACCOUNTS_HANDOFF_NOTICE": "1",
            "STATUSLINE_TZ": "UTC",
            "ROUTER_TEST_LOG": str(log_path),
            "ROUTER_TEST_FINISH_AFTER": "2",
            "ROUTER_TEST_PACED": "first",
            "ROUTER_TEST_LINGER": "3",
            "PYTHONPATH": str(REPO / "bin"),
        }
    )
    process = subprocess.run(
        [sys.executable, str(REPO / "bin" / "claude-router.py")],
        cwd=tmp_path,
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        text=True,
        timeout=30,
    )
    events = [json.loads(line) for line in log_path.read_text().splitlines()]
    return events, process


def test_a_session_on_a_paced_account_finishes_where_it_is_once_the_days_share_is_spent(tmp_path):
    # Moving every running session off at once rebuilt each one's context on the account it
    # landed on and herded them onto one account; only new work goes elsewhere.
    events, process = _run_paced_router(tmp_path)

    assert ([e["event"] for e in events], process.returncode) == (["launch", "finished"], 0)


def test_a_planned_move_waits_for_the_workflow_in_flight(tmp_path):
    events = _run_router_with_in_flight_workflow(tmp_path, grace="60", finish_after="2")

    launches = [e for e in events if e["event"] == "launch"]
    finished = next(e for e in events if e["event"] == "finished")

    assert [l["label"] for l in launches] == ["first", "second"]
    assert launches[1]["t"] > finished["t"]
    assert "wf_one" not in launches[1]["last"]


def test_a_planned_fable_move_survives_the_wait_for_a_workflow_and_is_made_once(tmp_path):
    events = _run_router_with_in_flight_workflow(
        tmp_path, grace="60", finish_after="2", fable=True
    )

    launches = [e for e in events if e["event"] == "launch"]

    assert [l["label"] for l in launches] == ["first", "second"]


def test_a_move_past_the_grace_names_the_workflow_it_killed(tmp_path):
    events = _run_router_with_in_flight_workflow(tmp_path, grace="0", finish_after="10")

    launches = [e for e in events if e["event"] == "launch"]

    assert [l["label"] for l in launches] == ["first", "second"]
    assert "wf_one" in launches[1]["last"]


def test_a_forgotten_account_moves_its_session_without_waiting_for_the_workflow(tmp_path):
    events = _run_router_with_in_flight_workflow(
        tmp_path, grace="60", finish_after="10", forget=True
    )

    launches = [e for e in events if e["event"] == "launch"]

    assert [l["label"] for l in launches] == ["first", "second"]
    assert not any(e["event"] == "finished" for e in events)
    assert "account removed from this machine" in launches[1]["last"]


class TestLaunchPromptWalk:
    def test_two_positionals_leave_the_arguments_alone(self):
        args = ["--dangerously-skip-permissions", "one", "two"]

        assert claude_router.without_launch_prompt(args) == args

    def test_a_single_value_options_value_is_not_the_prompt(self):
        args = ["--model", "opus"]

        assert claude_router.without_launch_prompt(args) == args

    def test_a_variadic_options_values_are_not_the_prompt(self):
        args = ["--add-dir", "one", "two", "--dangerously-skip-permissions", "brief"]

        assert claude_router.without_launch_prompt(args) == args[:-1]

    def test_an_option_that_carries_its_value_consumes_nothing_after_it(self):
        args = ["--model=opus", "brief"]

        assert claude_router.without_launch_prompt(args) == args[:-1]

    def test_an_option_the_walk_does_not_know_leaves_the_arguments_alone(self):
        args = ["--system-prompt-file", "brief.md", "--dangerously-skip-permissions"]

        assert claude_router.without_launch_prompt(args) == args


class TestRouterState:
    def test_every_move_is_counted_and_the_last_twenty_timed_where_the_status_line_carries_them_forward(
        self, tmp_path
    ):
        state = tmp_path / "account-router-1.json"

        claude_router.seed_router_state(state, list(range(100, 125)), "s-1", str(tmp_path))

        seeded = json.loads(state.read_text())
        assert (seeded["handoffs"], seeded["handoff_times"]) == (25, list(range(105, 125)))

    def test_a_session_that_never_moved_still_publishes_a_state_file(self, tmp_path):
        state = tmp_path / "account-router-1.json"

        claude_router.seed_router_state(state, [], "s-1", str(tmp_path))

        assert json.loads(state.read_text())["cwd"] == str(tmp_path)


# The first launch removes the directory the router runs in, then either switches
# the mode and keeps working for a while, or records a session limit and exits.
_REMOVED_CWD_FAKE_CLAUDE = (
    "#!/usr/bin/env python3\n"
    + _SWAP_MODE
    + "import json, os, shutil, sys, time\n"
    "from datetime import datetime, timezone\n"
    "from pathlib import Path\n"
    "args = sys.argv[1:]\n"
    "sid = next(args[args.index(f) + 1] for f in ('--session-id', '--resume') if f in args)\n"
    "home = Path(os.environ['HOME'])\n"
    "log = Path(os.environ['ROUTER_TEST_LOG'])\n"
    "def note(event):\n"
    "    with log.open('a') as f:\n"
    "        f.write(json.dumps({'event': event, 'label': os.environ['ACCOUNTS_ROUTED_LABEL'], 'session_id': sid}) + '\\n')\n"
    "note('launch')\n"
    "Path(os.environ['ACCOUNTS_ROUTER_STATE']).write_text(\n"
    "    json.dumps({'session_id': sid, 'model': 'Opus', 'effort': 'high'})\n"
    ")\n"
    "shutil.rmtree(os.getcwd())\n"
    "if os.environ.get('ROUTER_TEST_LIMIT_TEXT'):\n"
    "    # Unpinned, so the limit has another account to move to.\n"
    "    swap_mode(\n"
    "        json.dumps({'version': 2, 'mode': 'auto', 'global_generation': 1})\n"
    "    )\n"
    "    project = home / '.claude' / 'projects' / 'p'\n"
    "    project.mkdir(parents=True, exist_ok=True)\n"
    "    (project / f'{sid}.jsonl').write_text(json.dumps({\n"
    "        'type': 'assistant', 'isApiErrorMessage': True, 'apiErrorStatus': 429,\n"
    "        'error': 'rate_limit', 'timestamp': datetime.now(timezone.utc).isoformat(),\n"
    "        'message': {'content': [{'type': 'text', 'text': os.environ['ROUTER_TEST_LIMIT_TEXT']}]},\n"
    "    }) + '\\n')\n"
    "    sys.exit(0)\n"
    "swap_mode(\n"
    "    json.dumps({'version': 2, 'mode': 'set', 'label': 'second', 'global_generation': 2})\n"
    ")\n"
    "time.sleep(1.5)\n"
    "note('finished')\n"
)


def _run_router_whose_directory_is_removed(tmp_path, *, limit_text=""):
    home = _two_account_home(tmp_path)
    lane = tmp_path / "lane"
    lane.mkdir()
    log_path = tmp_path / "launches.jsonl"
    fake_claude = tmp_path / "fake-claude"
    fake_claude.write_text(_REMOVED_CWD_FAKE_CLAUDE)
    fake_claude.chmod(0o755)
    env = os.environ.copy()
    env.pop("ACCOUNTS_PIN", None)
    env.update(
        {
            "HOME": str(home),
            "CLAUDE_REAL_BIN": str(fake_claude),
            "ACCOUNTS_ROUTER_INTERVAL": "0.2",
            "ROUTER_TEST_LOG": str(log_path),
            "ROUTER_TEST_LIMIT_TEXT": limit_text,
            "PYTHONPATH": str(REPO / "bin"),
        }
    )
    result = subprocess.run(
        [sys.executable, str(REPO / "bin" / "claude-router.py")],
        cwd=lane,
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        text=True,
        timeout=30,
    )
    events = [json.loads(line) for line in log_path.read_text().splitlines()]
    return result, events


def test_a_session_whose_directory_was_removed_works_on_through_a_planned_move(tmp_path):
    result, events = _run_router_whose_directory_is_removed(tmp_path)

    assert [(e["event"], e["label"]) for e in events] == [
        ("launch", "first"),
        ("finished", "first"),
    ]
    assert result.returncode == 0


def test_a_session_whose_directory_was_removed_is_left_saved_instead_of_relaunched(tmp_path):
    result, events = _run_router_whose_directory_is_removed(
        tmp_path, limit_text=claude_router.SESSION_LIMIT_TEXT
    )

    assert [(e["event"], e["label"]) for e in events] == [("launch", "first")]
    assert result.returncode == 1
    assert f"resume it with `claude --resume {events[0]['session_id']}`" in result.stderr


def _removed_directory_harness(
    monkeypatch, tmp_path, session_id, ticks, *, mode=None, removed_on="poll"
):
    """A supervised child on FIRST whose directory is removed on its first poll,
    or while the router stops it."""
    lane = tmp_path / "lane"
    lane.mkdir()
    monkeypatch.chdir(lane)
    monkeypatch.setenv("HOME", str(tmp_path))
    stopped = []
    polls = []

    def remove_lane():
        if lane.exists():
            lane.rmdir()

    class Child:
        def poll(self):
            polls.append(True)
            if removed_on == "poll":
                remove_lane()
            return None if len(polls) <= ticks else 0

        def wait(self):
            return 0

    monkeypatch.setattr(
        claude_router,
        "initial_session_args",
        lambda args: ([*args, "--resume", session_id], session_id),
    )
    monkeypatch.setattr(claude_router.accounts, "select_profile", lambda **_kw: SECOND)
    monkeypatch.setattr(
        claude_router.accounts,
        "load_mode_snapshot",
        mode or (lambda: ({"mode": "auto"}, (1, 1))),
    )
    monkeypatch.setattr(claude_router.accounts, "upsert_session_lease", lambda *_a: None)
    monkeypatch.setattr(claude_router.accounts, "remove_session_lease", lambda *_a: None)
    monkeypatch.setattr(claude_router, "first_route", lambda *_a: (FIRST, None))
    monkeypatch.setattr(claude_router.subprocess, "Popen", lambda *_a, **_kw: Child())
    monkeypatch.setattr(claude_router.time, "sleep", lambda _seconds: None)
    monkeypatch.setattr(
        claude_router,
        "read_router_state",
        lambda _path: {"session_id": session_id, "model": "Opus 5"},
    )

    def stop(child, *_):
        stopped.append(child)
        if removed_on == "stop":
            remove_lane()
        return []

    monkeypatch.setattr(claude_router, "stop_for_handoff", stop)
    return stopped, polls


def test_a_strict_wall_stops_a_session_whose_directory_was_removed_and_says_why(
    tmp_path, monkeypatch, capsys
):
    monkeypatch.setenv("ACCOUNTS_STRICT_QUOTA", "1")
    stopped, _polls = _removed_directory_harness(
        monkeypatch, tmp_path, str(uuid.uuid4()), 3
    )
    monkeypatch.setattr(claude_router.accounts, "hard_session_limit_enabled", lambda: True)
    monkeypatch.setattr(
        claude_router.accounts, "profile_session_limit_reached", lambda label: label == "first"
    )

    assert claude_router.run_supervised([]) == 1

    err = capsys.readouterr().err
    assert len(stopped) == 1
    assert "working directory was removed" in err
    assert "bill the overage" not in err


def test_a_directory_removed_while_the_child_is_stopped_ends_the_move(
    tmp_path, monkeypatch, capsys
):
    stopped, polls = _removed_directory_harness(
        monkeypatch,
        tmp_path,
        str(uuid.uuid4()),
        3,
        mode=lambda: _set_changed(polls),
        removed_on="stop",
    )
    monkeypatch.setattr(
        claude_router, "take_handoff_brief", lambda _s: pytest.fail("the brief was used up")
    )

    assert claude_router.run_supervised([]) == 1

    assert len(stopped) == 1
    assert "working directory was removed" in capsys.readouterr().err


def test_a_fable_wall_crossed_in_place_and_read_at_exit_ends_cleanly(tmp_path, monkeypatch):
    _stopped, _polls = _removed_directory_harness(
        monkeypatch, tmp_path, str(uuid.uuid4()), 3
    )
    transcript = tmp_path / "session.jsonl"
    transcript.write_text("")
    monkeypatch.setattr(claude_router, "session_transcript_path", lambda _sid: transcript)
    # Three ticks read nothing; the read at exit finds the rejection.
    limits = iter([None, None, None, "fable"])
    monkeypatch.setattr(
        claude_router,
        "read_new_session_limit",
        lambda _path, offset, **_kw: (next(limits, None), offset),
    )
    monkeypatch.setattr(claude_router, "mark_detected_limit", lambda *_a: None)

    assert claude_router.run_supervised(["--model", "fable"]) == 0


def _auto_then_fable(polls):
    return ({"mode": "auto"}, (1, 1)) if not polls else ({"mode": "fable"}, (2, 2))


def _set_changed(polls):
    return ({"mode": "set", "label": "second"}, (1, 1) if not polls else (2, 2))


# Each case drives one planning branch: (args, rendered model, mode, pick,
# handoff target, fable exhausted, near the wall).
PLANNED_MOVE_BRANCHES = {
    "fable-mode-then-departure": (
        [],
        "Opus 5",
        _auto_then_fable,
        lambda polls, kw: None if kw.get("require_fable") and len(polls) < 2 else SECOND,
        None,
        False,
        False,
    ),
    "set-change-on-fable": (
        ["--model", "fable"],
        "Fable 5",
        _set_changed,
        lambda _polls, kw: None if kw.get("require_fable") else SECOND,
        None,
        False,
        False,
    ),
    "fable-handoff-target": (
        ["--model", "fable"],
        "Fable 5",
        lambda _polls: ({"mode": "auto"}, (1, 1)),
        lambda _polls, _kw: SECOND,
        "second",
        False,
        False,
    ),
    "fable-exhausted": (
        # No render yet, so the fallback the user passed is not known to be in place.
        ["--model", "fable", "--fallback-model", "sonnet"],
        None,
        lambda _polls: ({"mode": "auto"}, (1, 1)),
        lambda _polls, _kw: SECOND,
        None,
        True,
        False,
    ),
    "set-pin-elsewhere": (
        [],
        "Opus 5",
        lambda _polls: ({"mode": "set", "label": "second"}, (1, 1)),
        lambda _polls, _kw: SECOND,
        "second",
        False,
        False,
    ),
    "auto-near-wall": (
        [],
        "Opus 5",
        lambda _polls: ({"mode": "auto"}, (1, 1)),
        lambda _polls, _kw: SECOND,
        "second",
        False,
        True,
    ),
}


@pytest.mark.parametrize("branch", list(PLANNED_MOVE_BRANCHES))
def test_a_planned_pick_for_a_removed_directory_leaves_the_lease_alone(
    tmp_path, monkeypatch, branch
):
    args, rendered, mode, pick, _target, exhausted, near_wall = PLANNED_MOVE_BRANCHES[branch]
    session_id = str(uuid.uuid4())
    _stopped, polls = _removed_directory_harness(
        monkeypatch, tmp_path, session_id, 3, mode=lambda: mode(polls)
    )
    monkeypatch.setattr(
        claude_router,
        "read_router_state",
        lambda _path: {"session_id": session_id, "model": rendered},
    )
    picks = []
    monkeypatch.setattr(
        claude_router.accounts,
        "select_profile",
        lambda **kw: picks.append(kw.get("lease_pid")) or pick(polls, kw),
    )
    monkeypatch.setattr(claude_router.accounts, "profile_fable_exhausted", lambda _l: exhausted)
    monkeypatch.setattr(claude_router.accounts, "profile_near_wall", lambda _l: near_wall)

    claude_router.run_supervised(args)

    assert set(picks) <= {None}


def test_the_removed_directory_notice_names_no_session_that_was_never_saved(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("HOME", str(tmp_path))

    notice = claude_router.removed_directory_notice(str(uuid.uuid4()))

    assert "--resume" not in notice


def test_a_launch_in_a_removed_directory_exits_without_starting_claude(
    tmp_path, monkeypatch, capsys
):
    lane = tmp_path / "lane"
    lane.mkdir()
    monkeypatch.chdir(lane)
    lane.rmdir()
    monkeypatch.setattr(
        claude_router,
        "first_route",
        lambda *_a: pytest.fail("a launch from a removed directory was routed"),
    )

    assert claude_router.run_supervised([]) == 1
    assert "working directory was removed" in capsys.readouterr().err


class FakeClock:
    """Wall clock that moves only when the router sleeps."""

    def __init__(self, now=1_000_000.0):
        self.now = now
        self.slept = []

    def time(self):
        return self.now

    def sleep(self, seconds):
        self.slept.append(seconds)
        self.now += seconds


HELD = {
    "profile": "/profiles/first",
    "label": "first",
    "email": "first@example.com",
    "org_uuid": "org-first",
}


def fake_hold_board(monkeypatch, clock, routes, resets=None):
    """select_profile answers from `routes` in order; the board names `resets` in order."""
    routes = iter(routes)
    resets = iter(resets or [clock.now + 3600] * 10)
    monkeypatch.setattr(claude_router.time, "time", clock.time)
    monkeypatch.setattr(claude_router.time, "sleep", clock.sleep)
    monkeypatch.setattr(claude_router.accounts, "select_profile", lambda **_kw: next(routes))
    # raising=False: the pin against the old code must fail on its return code, not here.
    monkeypatch.setattr(
        claude_router.accounts, "next_routable_at", lambda **_kw: next(resets), raising=False
    )
    monkeypatch.setattr(claude_router.accounts, "poll_and_write_snapshot", lambda: 0)


class TestHoldForReset:
    def hold_and_resume(self, tmp_path, monkeypatch, left_running):
        session_id = str(uuid.uuid4())
        transcript = tmp_path / ".claude" / "projects" / "-w" / f"{session_id}.jsonl"
        transcript.parent.mkdir(parents=True)
        transcript.write_text("{}\n")
        monkeypatch.setenv("HOME", str(tmp_path))
        monkeypatch.setenv("ACCOUNTS_HOLD_FOR_RESET", "1")
        clock = FakeClock()
        launches = []

        class Child:
            def __init__(self, running):
                self.running = running

            def poll(self):
                return None if self.running else 0

            def wait(self):
                return 0

        fake_hold_board(monkeypatch, clock, [HELD, HELD])
        monkeypatch.setattr(
            claude_router,
            "initial_session_args",
            lambda _args: (["brief", "--resume", session_id], session_id),
        )
        monkeypatch.setattr(claude_router.accounts, "hard_session_limit_enabled", lambda: True)
        monkeypatch.setattr(
            claude_router.accounts,
            "profile_session_limit_reached",
            lambda _label: len(launches) == 1,
        )
        monkeypatch.setattr(claude_router, "session_limit_route", lambda *_a, **_k: None)
        monkeypatch.setattr(
            claude_router.accounts,
            "load_mode_snapshot",
            lambda: ({"mode": "auto", "label": None}, (1, 1)),
        )
        monkeypatch.setattr(claude_router.accounts, "upsert_session_lease", lambda *_a: None)
        monkeypatch.setattr(claude_router.accounts, "remove_session_lease", lambda *_a: None)
        monkeypatch.setattr(
            claude_router.subprocess,
            "Popen",
            lambda command, **_kw: launches.append(command) or Child(len(launches) == 1),
        )
        monkeypatch.setattr(
            claude_router,
            "read_router_state",
            lambda _path: {"session_id": session_id, "model": "Opus 5"},
        )
        monkeypatch.setattr(claude_router, "stop_for_handoff", lambda *_: left_running)
        seeded = []
        monkeypatch.setattr(claude_router, "seed_router_state", lambda _path, times, *_a: seeded.append(list(times)))

        assert claude_router.run_supervised(["brief"]) == 0
        return launches[1][1:], seeded

    def test_a_hard_limit_with_no_route_holds_and_resumes_with_the_hold_notice(
        self, tmp_path, monkeypatch
    ):
        relaunch, seeded = self.hold_and_resume(tmp_path, monkeypatch, [])

        assert claude_router.prompt_arg_index(relaunch) == len(relaunch) - 1
        assert relaunch[-1].startswith("The account router held this session from ")
        assert "(session limit)" in relaunch[-1]
        assert [len(times) for times in seeded] == [0, 1]

    def test_a_held_session_hears_which_background_shells_kept_running(
        self, tmp_path, monkeypatch
    ):
        shell = {"pid": 42, "task": "b7", "output": "/t/tasks/b7.output"}
        heard = []
        monkeypatch.setattr(
            claude_router,
            "relaunch_message",
            lambda notice, brief, in_flight=None, left_running=None: heard.append(left_running)
            or "relaunched",
        )

        self.hold_and_resume(tmp_path, monkeypatch, [shell])

        assert heard == [[shell]]

    def test_the_hold_wakes_after_the_soonest_reset_by_the_margin(self, monkeypatch):
        monkeypatch.setattr(claude_router.accounts, "next_routable_at", lambda **_kw: 1300.0)

        assert claude_router.hold_wake_at("general", 1000.0) == 1300.0 + claude_router.HOLD_MARGIN_S

    def test_a_hold_never_sleeps_past_the_recheck_interval(self, monkeypatch):
        # A five-hour reset that has slipped past leaves the weekly one as the
        # soonest moment; sleeping to it would park the session for days.
        monkeypatch.setattr(
            claude_router.accounts, "next_routable_at", lambda **_kw: 1000.0 + 6 * 86400
        )

        assert claude_router.hold_wake_at("general", 1000.0) == 1000.0 + claude_router.HOLD_RECHECK_S

    def test_a_board_with_no_reset_ahead_is_rechecked_later(self, monkeypatch):
        monkeypatch.setattr(claude_router.accounts, "next_routable_at", lambda **_kw: None)

        assert claude_router.hold_wake_at("general", 1000.0) == 1000.0 + claude_router.HOLD_RECHECK_S

    def test_a_board_that_still_shows_no_room_holds_again_to_the_next_reset(
        self, tmp_path, monkeypatch
    ):
        clock = FakeClock()
        first_reset, second_reset = clock.now + 200, clock.now + 600
        fake_hold_board(monkeypatch, clock, [None, HELD], [first_reset, second_reset])

        held = claude_router.hold_for_route(
            "general", 1, tmp_path / "account-router-1.json", {}, "session limit"
        )

        assert held[0] is HELD
        assert clock.now >= second_reset

    def test_the_hold_sleeps_in_short_slices_of_wall_clock_time(self, monkeypatch):
        clock = FakeClock()
        monkeypatch.setattr(claude_router.time, "time", clock.time)
        monkeypatch.setattr(claude_router.time, "sleep", clock.sleep)

        claude_router.sleep_until(clock.now + 3600)

        assert max(clock.slept) <= claude_router.HOLD_SLICE_S

    def test_the_state_file_says_when_the_hold_ends_and_why(self, tmp_path, monkeypatch):
        clock = FakeClock()
        state_path = tmp_path / "account-router-1.json"
        seen = []
        fake_hold_board(monkeypatch, clock, [HELD], [clock.now + 600])
        monkeypatch.setattr(
            claude_router.time,
            "sleep",
            lambda seconds: seen.append(json.loads(state_path.read_text())) or clock.sleep(seconds),
        )

        claude_router.hold_for_route("general", 1, state_path, {"handoffs": 2}, "session limit")

        assert seen[0]["held_until"] == int(clock.now)
        assert seen[0]["held_reason"] == "session limit"
        assert seen[0]["cwd"] == os.getcwd()

    def test_the_hold_line_names_the_resume_time_on_the_local_clock(
        self, tmp_path, monkeypatch, capsys
    ):
        clock = FakeClock()
        fake_hold_board(monkeypatch, clock, [HELD], [clock.now + 600])

        claude_router.hold_for_route("general", 1, tmp_path / "s.json", {}, "session limit")

        wake = clock.now
        assert f"holding until {claude_router.local_clock(wake)}" in capsys.readouterr().err

    def test_the_hold_refreshes_the_board_before_routing_again(self, tmp_path, monkeypatch):
        clock = FakeClock()
        order = []
        fake_hold_board(monkeypatch, clock, [HELD])
        monkeypatch.setattr(
            claude_router.accounts, "poll_and_write_snapshot", lambda: order.append("poll")
        )
        monkeypatch.setattr(
            claude_router.accounts,
            "select_profile",
            lambda **_kw: order.append("select") or HELD,
        )

        claude_router.hold_for_route("general", 1, tmp_path / "s.json", {}, "x")

        assert order == ["poll", "select"]

    def test_a_poll_already_running_elsewhere_does_not_end_the_hold(self, tmp_path, monkeypatch):
        clock = FakeClock()
        fake_hold_board(monkeypatch, clock, [HELD])

        def busy():
            raise claude_router.accounts.AccountsError("account collector is already running")

        monkeypatch.setattr(claude_router.accounts, "poll_and_write_snapshot", busy)

        held = claude_router.hold_for_route("general", 1, tmp_path / "s.json", {}, "x")

        assert held[0] is HELD

    def test_ctrl_c_ends_the_hold(self, tmp_path, monkeypatch):
        clock = FakeClock()
        fake_hold_board(monkeypatch, clock, [HELD])

        def interrupted(_seconds):
            raise KeyboardInterrupt

        monkeypatch.setattr(claude_router.time, "sleep", interrupted)

        assert claude_router.hold_for_route("general", 1, tmp_path / "s.json", {}, "x") is None

    def test_ctrl_c_before_the_first_sleep_ends_the_hold(self, tmp_path, monkeypatch):
        def interrupted(**_kw):
            raise KeyboardInterrupt

        monkeypatch.setattr(claude_router.accounts, "next_routable_at", interrupted)

        assert claude_router.hold_for_route("general", 1, tmp_path / "s.json", {}, "x") is None

    def test_a_resume_time_on_another_day_carries_the_date(self):
        tomorrow = time.time() + 86400

        assert " on " in claude_router.local_clock(tomorrow)
        assert " on " not in claude_router.local_clock(time.time())

    def test_a_launch_with_no_route_holds_before_opening(self, monkeypatch):
        monkeypatch.setenv("ACCOUNTS_HOLD_FOR_RESET", "1")
        clock = FakeClock()
        launches = []

        class Child:
            def poll(self):
                return 0

            def wait(self):
                return 0

        fake_hold_board(monkeypatch, clock, [None, HELD])
        monkeypatch.setattr(
            claude_router,
            "degraded_profile",
            lambda _reason: pytest.fail("opened on an exhausted account"),
        )
        monkeypatch.setattr(
            claude_router.accounts,
            "load_mode_snapshot",
            lambda: ({"mode": "auto", "label": None}, (1, 1)),
        )
        monkeypatch.setattr(claude_router.accounts, "upsert_session_lease", lambda *_a: None)
        monkeypatch.setattr(claude_router.accounts, "remove_session_lease", lambda *_a: None)
        monkeypatch.setattr(
            claude_router.subprocess,
            "Popen",
            lambda command, **_kw: launches.append(command) or Child(),
        )
        monkeypatch.setattr(claude_router, "read_router_state", lambda _path: {})

        assert claude_router.run_supervised(["brief"]) == 0
        assert "brief" in launches[0]

    def test_a_print_launch_with_no_route_holds_then_opens_the_claude_installed_by_then(
        self, monkeypatch
    ):
        monkeypatch.setenv("ACCOUNTS_HOLD_FOR_RESET", "1")
        monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
        clock = FakeClock()
        calls = []
        fake_hold_board(monkeypatch, clock, [None, HELD])
        monkeypatch.setattr(
            claude_router,
            "degraded_profile",
            lambda _reason: pytest.fail("opened on an exhausted account"),
        )
        monkeypatch.setattr(
            claude_router.subprocess,
            "call",
            lambda command, **kwargs: calls.append((command[0], kwargs)) or 0,
        )
        monkeypatch.setattr(
            claude_router, "claude_binary", lambda: "/versions/2" if clock.slept else "/versions/1"
        )

        assert claude_router.run_passthrough(["--print", "hello"]) == 0
        assert calls[0][0] == "/versions/2"
        assert calls[0][1]["env"]["CLAUDE_CONFIG_DIR"] == HELD["profile"]


    def test_a_hold_started_in_a_removed_directory_never_waits(self, tmp_path, monkeypatch):
        lane = tmp_path / "lane"
        lane.mkdir()
        monkeypatch.chdir(lane)
        lane.rmdir()
        fake_hold_board(monkeypatch, FakeClock(), [HELD])
        monkeypatch.setattr(
            claude_router, "sleep_until", lambda _wake_at: pytest.fail("the hold waited")
        )

        assert claude_router.hold_for_route(
            "general", 1, tmp_path / "account-router-1.json", {}, "session limit"
        ) is None

    def test_a_hold_whose_directory_is_removed_while_it_waits_ends_at_the_wake(
        self, tmp_path, monkeypatch, capsys
    ):
        clock = FakeClock()
        lane = tmp_path / "lane"
        lane.mkdir()
        monkeypatch.chdir(lane)
        fake_hold_board(monkeypatch, clock, [HELD])
        monkeypatch.setattr(
            claude_router, "sleep_until", lambda _wake_at: lane.exists() and lane.rmdir()
        )

        held = claude_router.hold_for_route(
            "general", 1, tmp_path / "account-router-1.json", {}, "session limit"
        )

        assert held is None
        assert "working directory was removed" in capsys.readouterr().err


def test_the_supervisor_reloads_routing_only_after_a_reinstall(monkeypatch):
    reloads = []
    monkeypatch.setattr(claude_router.importlib, "reload", reloads.append)
    monkeypatch.setattr(claude_router, "accounts_mtime", lambda: 2.0)

    assert claude_router.reload_accounts_on_install(2.0) == 2.0
    assert reloads == []
    assert claude_router.reload_accounts_on_install(1.0) == 2.0
    assert reloads == [claude_router.accounts]


TEAM, OTHER_TEAM = "org-team", "org-other-team"
MAX, OTHER_MAX = "org-max", "org-other-max"
OLD, ORIGIN = "0" * 8 + "-1111-4111-8111-" + "0" * 12, "0" * 8 + "-2222-4222-8222-" + "0" * 12
RUN = {"run_id": "wf_1", "script_path": "/s.js"}


class TestAnAccountMove:
    """What a session resumed on an account that does not own it is launched as."""

    @pytest.fixture
    def resume(self, monkeypatch, tmp_path):
        monkeypatch.setenv("HOME", str(tmp_path))
        projects = tmp_path / ".claude" / "projects" / "-work"
        projects.mkdir(parents=True)
        lane = tmp_path / "handoffs" / "lane"
        lane.mkdir(parents=True)
        (lane / "brief.md").write_text("Fix the widget.\n")
        monkeypatch.setenv("PHOTON_HANDOFF_DIR", str(lane))
        profile = tmp_path / "profile"
        profile.mkdir()
        types = {
            TEAM: "claude_team",
            OTHER_TEAM: "claude_team",
            MAX: "claude_max",
            OTHER_MAX: "claude_max",
            None: "claude_team",
        }
        monkeypatch.setattr(
            claude_router.accounts,
            "load_blobs",
            lambda: {"accounts": {o: {"org_uuid": o, "org_type": t} for o, t in types.items()}},
        )
        # The run the notice names has ended by the time the session is launched again.
        monkeypatch.setattr(claude_router, "in_flight_workflows", lambda _s: [])

        def run(target, transcripts, copies=True, flag="--resume"):
            for session_id, rows in transcripts.items():
                (projects / f"{session_id}.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))
            owner = {"accountUuid": "target", "organizationUuid": target}
            (profile / ".claude.json").write_text(json.dumps({"oauthAccount": owner}))
            selected = {"profile": str(profile), "label": "x", "email": "x@x", "org_uuid": target}
            launches, _handoffs, _polls = _fallback_harness(
                monkeypatch, OLD, {"mode": "auto", "label": None}, ticks=0
            )
            monkeypatch.setattr(claude_router.accounts, "select_profile", lambda **_kw: selected)
            monkeypatch.setattr(claude_router, "initial_session_args", lambda args: (args, OLD))
            monkeypatch.setattr(claude_router, "read_router_state", lambda _p: {})
            monkeypatch.setattr(claude_router, "session_transcript_path", TRANSCRIPT_PATH)
            forks = []

            def fork(command, **kwargs):
                forks.append(command)
                assert kwargs["env"]["CLAUDE_CONFIG_DIR"] == str(profile)
                copy_id = claude_router.option_value(command, "--session-id")
                (projects / f"{copy_id}.jsonl").write_text(json.dumps(owned_by(target)) + "\n")
                if not copies:
                    raise subprocess.TimeoutExpired(command, 1)

            monkeypatch.setattr(claude_router.subprocess, "run", fork)
            said = "Moved." + claude_router.resume_hint([RUN]) + " " + claude_router.WAIT_IF_IDLE
            assert claude_router.run_supervised([flag, OLD, said]) == 0
            return launches[0][0], forks, said

        return run

    @staticmethod
    def assert_copied(resumed):
        command, forks, _said = resumed
        assert claude_router.option_value(forks[0], "--resume") == OLD
        assert "--allow-account-switch" in forks[0] and "--fork-session" in forks[0]
        assert command[-3:-1] == ["--resume", claude_router.option_value(forks[0], "--session-id")]

    @staticmethod
    def assert_fresh(resumed):
        command, forks, _said = resumed
        assert forks == []
        assert "--resume" not in command
        assert claude_router.option_value(command, "--session-id") not in (None, OLD)
        assert command[-1].endswith("Fix the widget.")

    def test_within_one_organization_is_a_copy(self, resume):
        self.assert_copied(resume(TEAM, {OLD: [owned_by(TEAM)]}))

    def test_a_session_resumed_by_the_short_flag_is_a_copy_too(self, resume):
        self.assert_copied(resume(TEAM, {OLD: [owned_by(TEAM)]}, flag="-r"))

    def test_from_a_team_to_a_max_account_is_a_copy(self, resume):
        self.assert_copied(resume(MAX, {OLD: [owned_by(TEAM)]}))

    def test_between_two_teams_starts_fresh(self, resume):
        self.assert_fresh(resume(OTHER_TEAM, {OLD: [owned_by(TEAM)]}))

    def test_between_two_max_accounts_is_a_copy(self, resume):
        self.assert_copied(resume(OTHER_MAX, {OLD: [owned_by(MAX)]}))

    def test_outside_a_lane_between_two_max_accounts_is_a_copy(self, resume, monkeypatch):
        monkeypatch.delenv("PHOTON_HANDOFF_DIR")
        self.assert_copied(resume(OTHER_MAX, {OLD: [owned_by(MAX)]}))

    def test_from_a_max_to_a_team_account_starts_fresh(self, resume):
        self.assert_fresh(resume(TEAM, {OLD: [owned_by(MAX)]}))

    def test_from_an_account_this_machine_does_not_hold_starts_fresh(self, resume):
        self.assert_fresh(resume(MAX, {OLD: [owned_by("org-gone")]}))

    def test_a_team_session_that_ran_on_max_in_between_starts_fresh(self, resume):
        self.assert_fresh(resume(TEAM, {OLD: [owned_by(TEAM), owned_by(MAX), owned_by(TEAM)]}))

    @pytest.mark.parametrize(
        "row",
        [
            {"type": "user", "forkedFrom": {"sessionId": ORIGIN}},
            {"type": "user", "session_id": ORIGIN},
            {"type": "assistant", "requestSessionId": ORIGIN},
            {"type": "derived-from", "sessions": [{"id": ORIGIN, "via": "fork"}]},
        ],
        ids=["forked-from", "session-id", "request-session-id", "derived-from"],
    )
    def test_a_copy_of_a_session_that_ran_on_max_starts_fresh(self, resume, row):
        self.assert_fresh(resume(TEAM, {OLD: [owned_by(TEAM), row], ORIGIN: [owned_by(MAX)]}))

    @pytest.mark.parametrize(
        "rows",
        [
            [{"type": "user"}],
            [owned_by(TEAM), owned_by(None)],
            [owned_by(TEAM, via=None), owned_by(TEAM)],
            [owned_by(TEAM), {"type": "user", "forkedFrom": {"sessionId": ORIGIN}}],
        ],
        ids=["no-owner", "no-organization", "owner-from-before-moves-were-recorded", "origin-gone"],
    )
    def test_an_owner_that_cannot_be_read_starts_fresh(self, resume, rows):
        self.assert_fresh(resume(MAX, {OLD: rows}))

    @pytest.mark.parametrize("earlier", [owned_by(MAX), owned_by(MAX, via=None)], ids=["read", "unreadable"])
    def test_the_account_that_owns_it_resumes_it_as_it_is(self, resume, earlier):
        command, forks, said = resume(TEAM, {OLD: [earlier, owned_by(TEAM, account="target")]})
        assert forks == []
        assert command[1:4] == ["--resume", OLD, said]

    def test_a_copy_that_fails_leaves_the_question_to_a_person(self, resume, tmp_path):
        command, _forks, said = resume(TEAM, {OLD: [owned_by(TEAM)]}, copies=False)
        assert command[1:4] == ["--resume", OLD, said]
        assert [path.stem for path in tmp_path.glob(".claude/projects/*/*.jsonl")] == [OLD]

    def test_outside_a_lane_nothing_starts_fresh(self, resume, monkeypatch):
        monkeypatch.delenv("PHOTON_HANDOFF_DIR")
        command, _forks, said = resume(TEAM, {OLD: [owned_by(MAX)]})
        assert command[1:4] == ["--resume", OLD, said]

    @pytest.mark.parametrize("owner", [TEAM, MAX], ids=["copied", "fresh"])
    def test_the_lane_is_told_its_agents_are_dead_and_offered_no_resume(self, resume, owner):
        command, _forks, _said = resume(TEAM, {OLD: [owned_by(owner)]})
        assert claude_router.DEAD_WORK_NOTICE in command[-1]
        assert claude_router.resume_hint([RUN]) not in command[-1]

    def test_a_fresh_lane_reads_its_notes_and_is_not_told_to_wait(self, resume):
        command, _forks, _said = resume(TEAM, {OLD: [owned_by(MAX)]})
        for name in ("progress.md", "pr/", "inbox/", "git log", "git status"):
            assert name in command[-1]
        assert claude_router.WAIT_IF_IDLE not in command[-1]

    def test_a_lane_that_has_reported_is_not_sent_its_brief_again(self, resume, tmp_path):
        (tmp_path / "handoffs" / "lane" / "report.md").write_text("status: done\n")
        command, _forks, _said = resume(TEAM, {OLD: [owned_by(MAX)]})
        assert claude_router.REPORTED_NOTICE in command[-1]
        assert command[-1].endswith(claude_router.WAIT_IF_IDLE)

    def test_a_fresh_lane_moved_before_its_first_turn_keeps_its_brief(self, monkeypatch, tmp_path):
        monkeypatch.setenv("HOME", str(tmp_path))
        monkeypatch.setenv("PHOTON_HANDOFF_DIR", str(tmp_path))
        (tmp_path / "brief.md").write_text("Fix the widget.\n")
        projects = tmp_path / ".claude" / "projects" / "-work"
        projects.mkdir(parents=True)
        (projects / f"{OLD}.jsonl").write_text(json.dumps(owned_by(MAX)) + "\n")
        launches, _handoffs, _polls = _fallback_harness(monkeypatch, OLD, {"mode": "auto", "label": None}, ticks=3)
        monkeypatch.setattr(claude_router, "initial_session_args", lambda args: (args, OLD))
        monkeypatch.setattr(claude_router, "session_transcript_path", TRANSCRIPT_PATH)
        monkeypatch.setattr(
            claude_router.accounts,
            "select_profile",
            lambda **kw: {"first": SECOND}.get(kw["depart_from"]) if kw.get("depart_from") else FIRST,
        )
        monkeypatch.setattr(claude_router.accounts, "profile_near_wall", lambda _l: True)
        monkeypatch.setattr(claude_router, "read_router_state", lambda _p: {"model": "Opus 5"})

        assert claude_router.run_supervised(["--resume", OLD, "Power-off."]) == 0

        first, second = (launch[0] for launch in launches)
        assert any(arg.endswith("Fix the widget.") for arg in second)
        assert claude_router.option_value(second, "--session-id") == claude_router.option_value(first, "--session-id")


# Notes the file it runs from and its process, publishes its session as the status line does, and works until stopped.
_WORKING_FAKE_CLAUDE = """#!/usr/bin/env python3
import json, os, sys, time
from pathlib import Path
args = sys.argv[1:]
sid = next(args[args.index(f) + 1] for f in ("--session-id", "--resume") if f in args)
Path(os.environ["ACCOUNTS_ROUTER_STATE"]).write_text(
    json.dumps({"session_id": sid, "model": "Opus", "effort": "high"})
)
launch = {"binary": os.path.realpath(sys.argv[0]), "pid": os.getpid(), "router": os.getppid()}
with open(os.environ["ROUTER_TEST_LOG"], "a") as log:
    log.write(json.dumps(launch) + "\\n")
time.sleep(30)
"""


class TestTheBinaryARouterStarts:
    @staticmethod
    def add_version(home, version):
        binary = home / ".local/share/claude/versions" / version
        binary.parent.mkdir(parents=True, exist_ok=True)
        binary.write_text(_WORKING_FAKE_CLAUDE)
        binary.chmod(0o755)
        return binary

    @staticmethod
    def replace(path, put):
        new = path.with_name(".new")
        put(new)
        new.replace(path)

    def install_the_wrapper(self, home, started_on):
        def put(new):
            shutil.copy(REPO / "shell/claude-supervised", new)

        self.replace(home / ".local/bin/claude", put)
        return started_on

    def update_claude_and_remove_the_old_version(self, home, started_on):
        updated = self.add_version(home, "2.0.0")
        self.replace(home / ".local/bin/claude", lambda new: new.symlink_to(updated))
        started_on.unlink()
        return updated

    @staticmethod
    def launches(log, count):
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            lines = log.read_text().splitlines() if log.exists() else []
            if len(lines) >= count and lines[-1].endswith("}"):
                return [json.loads(line) for line in lines]
            time.sleep(0.05)
        pytest.fail(f"no launch {count}")

    @staticmethod
    def alive(pid):
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        return True

    @pytest.mark.parametrize(
        "change", ["install_the_wrapper", "update_claude_and_remove_the_old_version"]
    )
    def test_a_move_after_the_launcher_changed_leaves_one_router_and_one_claude_and_a_stop_none(
        self, change, tmp_path
    ):
        home = _two_account_home(tmp_path)
        started_on = self.add_version(home, "1.0.0")
        local_bin = home / ".local/bin"
        local_bin.mkdir(parents=True)
        (local_bin / "claude").symlink_to(started_on)
        routers = tmp_path / "routers"
        router = local_bin / "claude-router"
        router.write_text(
            f'#!/bin/sh\necho $$ >> "{routers}"\n'
            f'exec "{sys.executable}" "{REPO}/bin/claude-router.py" "$@"\n'
        )
        router.chmod(0o755)
        log = tmp_path / "launches.jsonl"
        env = {
            key: value
            for key, value in os.environ.items()
            if key not in ("ACCOUNTS_PIN", "ACCOUNTS_ROUTER_STATE", "CLAUDE_REAL_BIN", "CLAUDE_CONFIG_DIR")
        }
        env.update(
            HOME=str(home),
            ACCOUNTS_HARD_SESSION_LIMIT="1",
            ACCOUNTS_STRICT_QUOTA="1",
            ACCOUNTS_ROUTER_INTERVAL="0.05",
            ROUTER_TEST_LOG=str(log),
        )
        process = subprocess.Popen(
            [str(router)],
            cwd=tmp_path,
            env=env,
            start_new_session=True,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        try:
            self.launches(log, 1)
            expected = getattr(self, change)(home, started_on)
            mode = home / ".accounts/mode.json"
            moved = '{"version":2,"mode":"set","label":"second","global_generation":2}'
            self.replace(mode, lambda new: new.write_text(moved))
            first, second = self.launches(log, 2)

            assert (first["binary"], second["binary"]) == (str(started_on), str(expected))
            assert [int(pid) for pid in routers.read_text().split()] == [process.pid]
            assert second["router"] == process.pid
            assert not self.alive(first["pid"])

            resets = home / ".claude/account-resets.json"
            board = json.loads(resets.read_text())
            for row in board.values():
                row.update(five_hour_pct=100, last_seen=time.time())
            self.replace(resets, lambda new: new.write_text(json.dumps(board)))

            assert process.wait(timeout=15) == 1
            assert not self.alive(second["pid"])
        finally:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(process.pid, signal.SIGKILL)
            process.wait()

    def test_a_router_another_router_starts_becomes_the_claude_itself(self, tmp_path):
        fake_claude = tmp_path / "fake-claude"
        fake_claude.write_text('#!/bin/sh\necho "$$ $*"\n')
        fake_claude.chmod(0o755)
        env = {
            **os.environ,
            "HOME": str(tmp_path),
            "CLAUDE_REAL_BIN": str(fake_claude),
            "ACCOUNTS_ROUTER_STATE": f"/tmp/claude/account-router-{os.getpid()}.json",
        }

        process = subprocess.Popen(
            [sys.executable, str(REPO / "bin/claude-router.py"), "--resume", "s-1"],
            env=env,
            stdout=subprocess.PIPE,
            text=True,
        )

        assert process.communicate(timeout=15)[0] == f"{process.pid} --resume s-1\n"


TURN_ENDED = {"type": "system", "subtype": "turn_duration", "durationMs": 1200}
ANSWER = {"type": "assistant", "message": {"content": [{"type": "text", "text": "Done."}]}}
QUEUED = {"type": "queue-operation", "operation": "enqueue"}
UNQUEUED = {"type": "queue-operation", "operation": "remove"}
MID_TURN = {"type": "user", "message": {"content": [{"type": "tool_result", "content": "ok"}]}}


@pytest.mark.parametrize(
    ("rows", "rests"),
    [
        ([ANSWER, TURN_ENDED, {"type": "mode"}], True),
        ([ANSWER, TURN_ENDED, QUEUED, UNQUEUED], True),
        ([TURN_ENDED, MID_TURN], False),
        ([ANSWER, TURN_ENDED, QUEUED], False),
        ([ANSWER, {**TURN_ENDED, "pendingBackgroundAgentCount": 1}], False),
        ([ANSWER, {**TURN_ENDED, "pendingWorkflowCount": 1}], False),
        ([], False),
    ],
    ids=["ended", "queue-emptied", "mid-turn", "message-queued", "subagent-running", "workflow-running", "empty"],
)
def test_a_session_rests_only_between_turns_with_nothing_of_its_own_running(tmp_path, rows, rests):
    transcript = tmp_path / "s.jsonl"
    transcript.write_text("".join(json.dumps(row) + "\n" for row in rows))

    assert claude_router.at_rest(transcript) is rests


class TestLastResortMoves:
    """FIRST is the last-resort account and SECOND the one that can take work again, or the reverse."""

    @pytest.fixture
    def supervise(self, monkeypatch, tmp_path):
        def run(rows, *, lane=True, report=None, shells=(), workflows=(), room=True, at_wall=False, last="first", rejected=False):
            session_id = str(uuid.uuid4())
            launches, handoffs, _polls = _fallback_harness(
                monkeypatch, session_id, {"mode": "auto", "label": None}, ticks=4
            )
            transcript = tmp_path / f"{session_id}.jsonl"
            transcript.write_text("".join(json.dumps(row) + "\n" for row in [owned_by("o1"), *rows]))
            monkeypatch.delenv("PHOTON_HANDOFF_DIR", raising=False)
            if lane:
                (tmp_path / "brief.md").write_text("Fix the widget.\n")
                monkeypatch.setenv("PHOTON_HANDOFF_DIR", str(tmp_path))
            if report:
                (tmp_path / "report.md").write_text(report)
            asked = []

            def select(**kw):
                asked.append(kw)
                if kw.get("depart_from"):
                    return SECOND if room and kw.get("room_per_session") else None
                if kw.get("avoid_labels"):
                    return SECOND if kw["to_last_resort"] else None
                return FIRST

            router = claude_router
            monkeypatch.setattr(router.accounts, "select_profile", select)
            monkeypatch.setattr(router.accounts, "last_resort_patterns", lambda: [last])
            monkeypatch.setattr(router.accounts, "last_resort_return_due", lambda label: label == last and not at_wall)
            monkeypatch.setattr(router.accounts, "profile_near_wall", lambda _l: False)
            monkeypatch.setattr(router.accounts, "rehome_wanted", lambda _l: False)
            monkeypatch.setattr(router.accounts, "hold_for_reset_enabled", lambda: True)
            monkeypatch.setattr(router.accounts, "handoff_notice_enabled", lambda: True)
            monkeypatch.setattr(router.accounts, "hard_session_limit_enabled", lambda: True)
            monkeypatch.setattr(
                router.accounts, "profile_session_limit_reached", lambda label: at_wall and label == "first"
            )
            monkeypatch.setattr(router.accounts, "mark_session_limit", lambda *_a: None)
            monkeypatch.setattr(
                router, "read_new_session_limit",
                lambda _path, offset, **_kw: ("session" if rejected and len(launches) == 1 else None, offset),
            )
            monkeypatch.setattr(router, "hold_for_route", lambda *_a: pytest.fail("held"))
            monkeypatch.setattr(router, "session_transcript_path", lambda _s: transcript)
            monkeypatch.setattr(router, "background_shells", lambda _pid: list(shells))
            monkeypatch.setattr(router, "in_flight_workflows", lambda _s: list(workflows))
            # Any other planned move goes ahead over a Workflow once this has passed; this one never does.
            monkeypatch.setattr(router, "handoff_grace_s", lambda: 0.0)
            monkeypatch.setattr(router, "copy_session", lambda *_: "a-copy")
            monkeypatch.setattr(
                router, "read_router_state", lambda _p: {"session_id": session_id, "model": "Opus 5"}
            )
            assert router.run_supervised([]) == 0
            assert len(handoffs) == len(launches) - 1
            return [launch[0] for launch in launches], asked

        return run

    def test_a_lane_at_rest_goes_back_by_a_fresh_start(self, supervise):
        launched, _asked = supervise([ANSWER, TURN_ENDED])

        assert len(launched) == 2
        assert "--resume" not in launched[1]
        assert "(another account can take work again)" in launched[1][-1]
        assert launched[1][-1].endswith("Fix the widget.")

    @pytest.mark.parametrize(
        ("rows", "options"),
        [
            ([TURN_ENDED, MID_TURN], {}),
            ([ANSWER, TURN_ENDED], {"shells": [{"pid": 7, "task": "t", "output": "/o"}]}),
            ([ANSWER, TURN_ENDED], {"workflows": [{"run_id": "r", "script_path": "/s"}]}),
            ([ANSWER, TURN_ENDED], {"lane": False}),
            ([ANSWER, TURN_ENDED], {"report": "status: done\n"}),
            ([ANSWER, TURN_ENDED], {"room": False}),
            ([ANSWER, TURN_ENDED], {"last": "second"}),
        ],
        ids=["mid-turn", "shell-running", "workflow-in-flight", "not-a-lane", "reported", "no-room", "on-an-ordinary-account"],
    )
    def test_anything_else_stays_where_it_is(self, supervise, rows, options):
        launched, _asked = supervise(rows, **options)

        assert len(launched) == 1

    def test_a_turn_that_begins_during_the_pick_is_not_cut_off(self, supervise, monkeypatch):
        looks = iter([True, False])
        monkeypatch.setattr(claude_router, "at_rest", lambda _t: next(looks, False))

        launched, _asked = supervise([ANSWER, TURN_ENDED])

        assert len(launched) == 1

    def test_a_lane_with_no_room_to_go_back_asks_again_only_after_a_minute(self, supervise):
        _launched, asked = supervise([ANSWER, TURN_ENDED], room=False)

        assert len([kw for kw in asked if kw.get("room_per_session")]) == 1

    def test_an_idle_session_at_a_wall_stays_open_and_off_the_last_resort(self, supervise):
        launched, asked = supervise([ANSWER, TURN_ENDED], at_wall=True, last="second")

        assert len(launched) == 1
        assert [kw["to_last_resort"] for kw in asked if kw.get("avoid_labels")] == [False]

    @pytest.mark.parametrize(
        ("rows", "rejected"),
        [([TURN_ENDED, MID_TURN], False), ([ANSWER, TURN_ENDED], True)],
        ids=["in-a-turn", "its-turn-was-refused"],
    )
    def test_a_session_that_needs_a_turn_takes_the_last_resort_and_is_asked_for_notes(
        self, supervise, tmp_path, rows, rejected
    ):
        launched, _asked = supervise(rows, at_wall=True, last="second", rejected=rejected)

        assert len(launched) == 2
        assert f"bring progress.md in {tmp_path} up to date" in launched[1][-1]
