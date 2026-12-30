#!/usr/bin/env python3

from __future__ import annotations

import importlib
import json
import os
import re
import subprocess
import sys
import termios
import time
import uuid
from datetime import datetime
from pathlib import Path

import accounts
import remote_jobs


PASSTHROUGH_COMMANDS = {
    "agents",
    "auth",
    "auto-mode",
    "doctor",
    "gateway",
    "install",
    "mcp",
    "plugin",
    "plugins",
    "project",
    "setup-token",
    "ultrareview",
    "update",
    "upgrade",
}
PASSTHROUGH_FLAGS = {"-h", "--help", "-p", "--print", "-v", "--version"}
ROUTER_INTERVAL_S = 2.0
LEASE_HEARTBEAT_S = 5.0
FABLE_FALLBACK_MODEL = "opus"
DEFAULT_EFFORT = "high"
ULTRACODE_EFFORT = "ultracode"
DEFAULT_SESSION_NAME = "\u200b"
LEGACY_DEFAULT_SESSION_NAMES = {" ", "\u2063"}
ULTRACODE_ENV = "CLAUDE_ROUTER_ULTRACODE"
SESSION_LIMIT_TEXT = "You've hit your session limit"
FABLE_LIMIT_TEXT = "You've reached your Fable 5 limit."
# Ends every relaunch notice, handoff.sh's too.
WAIT_IF_IDLE = "Check what was in flight and relaunch it; if nothing was, reply in one line and wait."
HANDOFF_NOTICE = (
    "The account router moved this session from {old} to {new} ({reason})."
    " The previous process was stopped: any in-process workflow or subagent it"
    " owned is gone. " + WAIT_IF_IDLE
)
HANDOFF_GRACE_S = 1800
# Enough moves for the jobs board to count an hour of them on a lane bouncing between walled accounts.
HANDOFF_TIMES_KEPT = 20
RESUME_HINT = (
    " Workflows in flight when it stopped: {runs}. Resume each with"
    " Workflow({{scriptPath, resumeFromRunId}}); agents that finished replay from cache."
)
LEFT_RUNNING_HINT = (
    " Its background shells were left running: {shells}. Claude Code reports them"
    " stopped and sends no completion notice for them, so read each output file and"
    " check its pid rather than starting it again."
)
DEAD_WORK_NOTICE = (
    "Any review loop, workflow or agent it was running is dead, and none can be"
    " resumed by its run id here. Start again only what has no written result."
)
COPIED_NOTICE = (
    "The session moved to another account, so it goes on here as a copy of {old}"
    " under a new id. What its workflows and agents had written is under {dir}. "
    + DEAD_WORK_NOTICE
)
FRESH_NOTICE = (
    "This lane started fresh: its session moved to another account and could not"
    " be copied there, so nothing of its conversation is here. Uncommitted work is"
    " still in the worktree. Before anything else read progress.md, pr/ and inbox/"
    " (inbox/read/ too) in {handoff_dir}, then git log and git status, and go on"
    " from there. " + DEAD_WORK_NOTICE
)
REPORTED_NOTICE = (
    "This lane has already reported: read report.md there too, and do no more of"
    " brief.md unless a message asks for it."
)
COPY_TIMEOUT_S = 120
# How long an idle session whose quiet move could not be a copy is left before another is looked for.
QUIET_MOVE_RETRY_S = 1800.0
LAST_RESORT_ASK = (
    " {label} is this machine's last-resort account: once another account can take work again, the"
    " next turn that ends with nothing running moves this lane there. Unless it can be copied there,"
    " it starts fresh from brief.md with nothing of this conversation. So before you end any turn,"
    " bring progress.md in {handoff_dir} up to date: what is done, what was ruled out and why, the"
    " decisions, the next step."
)
# How long a session at rest waits before the board is asked again for an account to move it to.
REST_RETRY_S = 60.0
# The end of a transcript: far more than the bookkeeping lines Claude Code writes after a turn.
TRANSCRIPT_TAIL_BYTES = 65536
HANDOFF_REASONS = {
    "session": "session limit",
    "fable": "fable limit",
    "removed": "account removed from this machine",
    "returned": "another account can take work again",
}
HOLD_NOTICE = (
    "The account router held this session from {start} to {end} because no"
    " account had quota left ({reason}). The previous process was stopped: any"
    " in-process workflow or subagent it owned is gone. " + WAIT_IF_IDLE
)
HOLD_LAUNCH_REASON = "no account has quota for this model"
# Wake after the reset, not on it: the usage API lags the window by a minute or so.
HOLD_MARGIN_S = 120.0
HOLD_RECHECK_S = 15 * 60.0
# Short slices on the wall clock, so a suspended machine wakes on time, not late.
HOLD_SLICE_S = 30.0
# Option arity, read off `claude --help`. The CLI also accepts options it does
# not list, so a name missing from all four sets means the walk gives up.
FLAG_OPTIONS = frozenset(
    {
        "--allow-dangerously-skip-permissions",
        "--ax-screen-reader",
        "--background",
        "--bare",
        "--bg",
        "--brief",
        "--chrome",
        "-c",
        "--continue",
        "--dangerously-skip-permissions",
        "--disable-slash-commands",
        "--exclude-dynamic-system-prompt-sections",
        "--fork-session",
        "--forward-subagent-text",
        "-h",
        "--help",
        "--ide",
        "--include-hook-events",
        "--include-partial-messages",
        "--no-chrome",
        "--no-session-persistence",
        "-p",
        "--print",
        "--replay-user-messages",
        "--restricted",
        "--safe-mode",
        "--strict-mcp-config",
        "--tmux",
        "--verbose",
        "-v",
        "--version",
    }
)
SINGLE_VALUE_OPTIONS = frozenset(
    {
        "--agent",
        "--agents",
        "--append-system-prompt",
        "--autocompact",
        "--debug-file",
        "--effort",
        "--environment",
        "--fallback-model",
        "--input-format",
        "--json-schema",
        "--max-budget-usd",
        "--model",
        "-n",
        "--name",
        "--output-format",
        "--permission-mode",
        "--permission-prompts",
        "--plugin-dir",
        "--plugin-url",
        "--remote-control-session-name-prefix",
        "--session-id",
        "--setting-sources",
        "--settings",
        "--system-prompt",
        "--system-prompt-snapshot",
    }
)
OPTIONAL_VALUE_OPTIONS = frozenset(
    {
        "--cloud",
        "-d",
        "--debug",
        "--from-pr",
        "--prompt-suggestions",
        "--remote-control",
        "-r",
        "--resume",
        "--teleport",
        "-w",
        "--worktree",
    }
)
VARIADIC_OPTIONS = frozenset(
    {
        "--add-dir",
        "--allowedTools",
        "--allowed-tools",
        "--betas",
        "--disallowedTools",
        "--disallowed-tools",
        "--file",
        "--mcp-config",
        "--tools",
    }
)
SYNC_OUTPUT_ON = b"\x1b[?2026h"
SYNC_OUTPUT_OFF = b"\x1b[?2026l"
# Erase the screen and the scrollback, then home: the relaunch starts on a blank terminal.
CLEAR_SCREEN = b"\x1b[2J\x1b[3J\x1b[H"
# What Claude Code writes to the terminal as it exits (captured from 2.1.322 and 2.1.341), for a hard stop to write in its place.
CLAUDE_EXIT_SEQUENCE = (
    b"\x1b[?25h\x1b[?1004l\x1b[?1006l\x1b[?1003l\x1b[?1002l\x1b[?1000l\x1b[<u\x1b[<u"
    b"\x1b[?1049l\x1b[>4m\x1b[?2031l\x1b[?2004l\x1b(B\x0f\x1b[0m\x1b[?1016l\x1b[?7h"
    b"\x1b7\x1b[r\x1b8\x1b]0;\x07"
)
# Claude appends a transcript line about 0.1s after making it, 0.5s at most (measured on photon), so a hard
# stop waits for the transcript to sit this long untouched, and stops anyway at the cap.
TRANSCRIPT_QUIET_S = 2.0
TRANSCRIPT_QUIET_CAP_S = 15.0
# The prompt cache these sessions write lives an hour; a session idle that long resumes by rebuilding
# its context wherever it runs, so moving it then costs nothing extra.
CACHE_COLD_S = 3600.0


def claude_binary() -> str:
    """The real Claude, looked up at each launch: a router outlives installs and Claude updates,
    which replace ~/.local/bin/claude and remove old versions."""
    binary = accounts.native_claude_binary()
    if binary is None:
        raise RuntimeError("claude binary not found")
    return binary


def router_state_path(router_pid: int) -> Path:
    return Path(f"/tmp/claude/account-router-{router_pid}.json")


def started_by_a_router() -> bool:
    return os.environ.get("ACCOUNTS_ROUTER_STATE") == str(router_state_path(os.getppid()))


def is_interactive(args: list[str]) -> bool:
    if any(arg in PASSTHROUGH_FLAGS for arg in args):
        return False
    return not args or args[0] not in PASSTHROUGH_COMMANDS


def option_value(args: list[str], *names: str) -> str | None:
    for index, arg in enumerate(args):
        for name in names:
            if arg == name and index + 1 < len(args):
                return args[index + 1]
            prefix = f"{name}="
            if arg.startswith(prefix):
                return arg[len(prefix) :]
    return None


def explicit_session_id(args: list[str]) -> str | None:
    session_id = option_value(args, "--session-id")
    if session_id:
        return session_id
    if "--fork-session" in args:
        return None
    resumed = option_value(args, "--resume", "-r")
    try:
        return str(uuid.UUID(resumed)) if resumed else None
    except ValueError:
        return None


def initial_session_args(args: list[str]) -> tuple[list[str], str | None]:
    session_id = explicit_session_id(args)
    has_existing_selector = any(
        arg in {"-c", "--continue", "-r", "--resume", "--from-pr"}
        or arg.startswith("--resume=")
        or arg.startswith("--from-pr=")
        for arg in args
    )
    if session_id or has_existing_selector:
        return list(args), session_id
    session_id = str(uuid.uuid4())
    return [*args, "--session-id", session_id], session_id


def with_default_effort(args: list[str]) -> list[str]:
    if any(arg == "--effort" or arg.startswith("--effort=") for arg in args):
        return list(args)
    return [*args, "--effort", DEFAULT_EFFORT]


def with_default_session_name(args: list[str]) -> list[str]:
    updated = list(args)
    for index, arg in enumerate(updated):
        if arg in {"-n", "--name"}:
            if (
                index + 1 < len(updated)
                and updated[index + 1] in LEGACY_DEFAULT_SESSION_NAMES
            ):
                updated[index + 1] = DEFAULT_SESSION_NAME
            return updated
        if arg.startswith("--name="):
            if arg.partition("=")[2] in LEGACY_DEFAULT_SESSION_NAMES:
                updated[index] = f"--name={DEFAULT_SESSION_NAME}"
            return updated
    return [*updated, "--name", DEFAULT_SESSION_NAME]


def replace_model_args(args: list[str], model: str) -> list[str]:
    stripped: list[str] = []
    index = 0
    while index < len(args):
        arg = args[index]
        if arg == "--model":
            index += 2
            continue
        if arg.startswith("--model="):
            index += 1
            continue
        stripped.append(arg)
        index += 1
    return [*stripped, "--model", model]


def replace_effort_args(args: list[str], effort: str) -> list[str]:
    stripped: list[str] = []
    index = 0
    while index < len(args):
        arg = args[index]
        if arg == "--effort":
            index += 2
            continue
        if arg.startswith("--effort="):
            index += 1
            continue
        stripped.append(arg)
        index += 1
    return [*stripped, "--effort", effort]


def resume_session_args(
    args: list[str],
    session_id: str,
    model_override: str | None = None,
    effort_override: str | None = None,
) -> list[str]:
    stripped: list[str] = []
    index = 0
    while index < len(args):
        arg = args[index]
        if arg in {"-c", "--continue", "--fork-session"}:
            index += 1
            continue
        if arg in {"-r", "--resume", "--from-pr"}:
            index += 1
            if index < len(args) and not args[index].startswith("-"):
                index += 1
            continue
        if arg == "--session-id":
            index += 2
            continue
        if any(
            arg.startswith(prefix)
            for prefix in ("--resume=", "--session-id=", "--from-pr=")
        ):
            index += 1
            continue
        stripped.append(arg)
        index += 1
    if effort_override:
        stripped = replace_effort_args(stripped, effort_override)
    if model_override:
        stripped = replace_model_args(stripped, model_override)
    return [*stripped, "--resume", session_id]


def model_name(args: list[str], rendered_model: str | None = None) -> str | None:
    model = rendered_model or option_value(args, "--model")
    if model is None:
        try:
            settings = json.loads((Path.home() / ".claude" / "settings.json").read_text())
            model = settings.get("model")
        except (OSError, json.JSONDecodeError):
            model = None
    if model is None:
        return None
    normalized = str(model).lower()
    for alias in ("fable", "opus", "sonnet", "haiku"):
        if alias in normalized:
            return alias
    return str(model)


def model_family(args: list[str], rendered_model: str | None = None) -> str:
    return "fable" if model_name(args, rendered_model) == "fable" else "general"


def degraded_profile(reason: str) -> dict | None:
    """Quota decides which account to route to, never whether the app opens:
    reading history and resuming a session cost nothing, so exhaustion warns
    and launches instead of refusing. ACCOUNTS_STRICT_QUOTA=1 restores the
    refusal for unattended runs, where a doomed session is worse than a stop."""
    if os.environ.get("ACCOUNTS_STRICT_QUOTA") == "1":
        print(f"accounts: {reason}", file=sys.stderr)
        return None
    fallback = accounts.any_authenticated_profile()
    if fallback is None:
        print(f"accounts: {reason}, and no account is authenticated", file=sys.stderr)
        return None
    print(
        f"accounts: {reason} — opening on {fallback['label']} anyway."
        " Reading and resuming work; a model call will fail until a window resets.",
        file=sys.stderr,
    )
    return fallback


def routed_environment(
    selected: dict,
    state_path: Path,
    args: list[str],
) -> dict[str, str]:
    env = os.environ.copy()
    for key in (
        "CLAUDE_CODE_OAUTH_TOKEN",
        "CLAUDE_CONFIG_DIR",
        "ACCOUNTS_ROUTED_LABEL",
        "ACCOUNTS_ROUTED_EMAIL",
        "ACCOUNTS_ROUTED_ORG_UUID",
        ULTRACODE_ENV,
    ):
        env.pop(key, None)
    effort = option_value(args, "--effort")
    if effort is not None:
        env.pop("CLAUDE_CODE_EFFORT_LEVEL", None)
    if effort == ULTRACODE_EFFORT:
        env[ULTRACODE_ENV] = "1"
    env.update(
        {
            "CLAUDE_CONFIG_DIR": selected["profile"],
            "ACCOUNTS_ROUTED_LABEL": selected["label"],
            "ACCOUNTS_ROUTED_EMAIL": selected["email"],
            "ACCOUNTS_ROUTED_ORG_UUID": selected["org_uuid"],
            "ACCOUNTS_ROUTER_STATE": str(state_path),
        }
    )
    return env


def read_router_state(path: Path) -> dict:
    try:
        state = json.loads(path.read_text())
    except (OSError, json.JSONDecodeError):
        return {}
    return state if isinstance(state, dict) else {}


def session_transcript_path(session_id: str | None) -> Path | None:
    if session_id is None:
        return None
    try:
        return next(
            (Path.home() / ".claude" / "projects").glob(
                f"*/{session_id}.jsonl"
            ),
            None,
        )
    except OSError:
        return None


def transcript_size(path: Path | None) -> int:
    if path is None:
        return 0
    try:
        return path.stat().st_size
    except OSError:
        return 0


def handoff_notice(old_label: str, new_label: str, limit_kind: str | None) -> str:
    reason = HANDOFF_REASONS.get(limit_kind or "", "routing change")
    return HANDOFF_NOTICE.format(old=old_label, new=new_label, reason=reason) + last_resort_ask(new_label)


def last_resort_ask(label: str) -> str:
    """What a lane landing on a last-resort account is told, since it leaves by starting over."""
    if lane_brief() is None or not accounts.is_last_resort(label):
        return ""
    return LAST_RESORT_ASK.format(label=label, handoff_dir=os.environ["PHOTON_HANDOFF_DIR"])


def handoff_brief_path(session_id: str) -> Path:
    return accounts.HANDOFF_BRIEFS_PATH / f"{session_id}.json"


def take_handoff_brief(session_id: str | None) -> tuple[str | None, str | None]:
    """The prompt and model a session left for its next relaunch; each brief is used once."""
    if not session_id:
        return None, None
    path = handoff_brief_path(session_id)
    try:
        raw = path.read_text()
    except OSError:
        return None, None
    path.unlink(missing_ok=True)
    try:
        brief = json.loads(raw)
    except ValueError:
        print(f"accounts: ignored an unreadable handoff brief for {session_id}", file=sys.stderr)
        return None, None
    if not isinstance(brief, dict):
        return None, None
    prompt = brief.get("prompt")
    model = brief.get("model")
    prompt = " ".join(prompt.split()) if isinstance(prompt, str) and prompt.strip() else None
    model = model if isinstance(model, str) and model.strip() else None
    return prompt, model


def relaunch_message(
    notice: str | None,
    brief_prompt: str | None,
    in_flight: list[dict] | None = None,
    left_running: list[dict] | None = None,
) -> str | None:
    if notice and in_flight:
        notice += resume_hint(in_flight)
    if notice and left_running:
        notice += left_running_hint(left_running)
    parts = [part for part in (notice, brief_prompt) if part]
    return " ".join(parts) or None


def resume_hint(in_flight: list[dict]) -> str:
    runs = ", ".join(f"{run['run_id']} (script {run['script_path']})" for run in in_flight)
    return RESUME_HINT.format(runs=runs)


def left_running_hint(shells: list[dict]) -> str:
    listed = ", ".join(
        f"task {shell['task']} (pid {shell['pid']}, output {shell['output']})" for shell in shells
    )
    return LEFT_RUNNING_HINT.format(shells=listed)


def workflow_launches(transcript: Path) -> list[dict]:
    """Every Workflow the session launched: run id and script path, from its transcript."""
    inputs: dict[str, dict] = {}
    runs: list[dict] = []
    try:
        lines = transcript.read_text().splitlines()
    except OSError:
        return runs
    for line in lines:
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        content = entry.get("message", {}).get("content")
        if not isinstance(content, list):
            continue
        for block in content:
            if not isinstance(block, dict):
                continue
            if block.get("type") == "tool_use" and block.get("name") == "Workflow":
                inputs[block.get("id", "")] = block.get("input") or {}
            if block.get("type") != "tool_result" or block.get("tool_use_id") not in inputs:
                continue
            text = block.get("content")
            if isinstance(text, list):
                text = " ".join(part.get("text", "") for part in text if isinstance(part, dict))
            if not isinstance(text, str):
                continue
            run_id = re.search(r"Run ID: (wf_[\w-]+)", text)
            if not run_id:
                continue
            script = re.search(r"Script file: (\S+)", text)
            launched = inputs[block["tool_use_id"]]
            runs.append(
                {
                    "run_id": run_id.group(1),
                    "script_path": (script.group(1) if script else launched.get("scriptPath")) or "",
                }
            )
    return runs


def cache_cold(session_id: str | None, now: float) -> bool:
    """Whether the session and its subagents have written nothing for CACHE_COLD_S."""
    transcript = session_transcript_path(session_id)
    if transcript is None:
        return False
    try:
        if now - transcript.stat().st_mtime < CACHE_COLD_S:
            return False
        # A subagent writes only under the session's directory while the transcript waits on it.
        session_dir = transcript.parent / str(session_id)
        return all(now - path.stat().st_mtime >= CACHE_COLD_S for path in session_dir.rglob("*"))
    except OSError:
        return False


def at_rest(transcript: Path | None) -> bool:
    """Whether the session's last turn has ended with no message queued for another and no agent or
    Workflow of its own still running, as Claude Code records at the end of each turn."""
    if transcript is None:
        return False
    try:
        with transcript.open("rb") as handle:
            handle.seek(max(0, transcript.stat().st_size - TRANSCRIPT_TAIL_BYTES))
            lines = handle.read().splitlines()
    except OSError:
        return False
    queued = 0
    for line in reversed(lines):
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if not isinstance(row, dict):
            continue
        if row.get("type") == "queue-operation":
            queued += 1 if row.get("operation") == "enqueue" else -1
        elif row.get("type") in {"user", "assistant"}:
            return False
        elif row.get("subtype") == "turn_duration":
            running = row.get("pendingWorkflowCount") or row.get("pendingBackgroundAgentCount")
            return queued <= 0 and not running
    return False


def in_flight_workflows(session_id: str | None) -> list[dict]:
    """Workflows the session launched that have a transcript directory but no completed state."""
    transcript = session_transcript_path(session_id)
    if transcript is None:
        return []
    session_dir = transcript.parent / str(session_id)
    return [
        run
        for run in workflow_launches(transcript)
        if (session_dir / "subagents" / "workflows" / run["run_id"]).is_dir()
        and not (session_dir / "workflows" / f"{run['run_id']}.json").exists()
    ]


def accounts_mtime() -> float | None:
    try:
        return Path(accounts.__file__).stat().st_mtime
    except OSError:
        return None


def reload_accounts_on_install(loaded_mtime: float | None) -> float | None:
    """A supervisor outlives many installs; routing policy follows the installed router."""
    mtime = accounts_mtime()
    if mtime is None or mtime == loaded_mtime:
        return loaded_mtime
    try:
        importlib.reload(accounts)
    except Exception as exc:
        accounts.log_line(f"router reload failed, keeping the loaded copy: {exc!r}", echo=False)
    return mtime


def handoff_grace_s() -> float:
    try:
        return float(os.environ.get("ACCOUNTS_HANDOFF_GRACE_S", HANDOFF_GRACE_S))
    except ValueError:
        return HANDOFF_GRACE_S


def prompt_arg_index(args: list[str]) -> int | None:
    """Index of the sole positional prompt, or None when the walk is unsure —
    dropping an option's value would be worse than keeping the prompt."""
    found: int | None = None
    index = 0
    while index < len(args):
        arg = args[index]
        index += 1
        if not arg.startswith("-"):
            if found is not None:
                return None
            found = index - 1
        elif "=" in arg or arg in FLAG_OPTIONS:
            continue
        elif arg in SINGLE_VALUE_OPTIONS:
            index += 1
        elif arg in VARIADIC_OPTIONS:
            while index < len(args) and not args[index].startswith("-"):
                index += 1
        elif arg in OPTIONAL_VALUE_OPTIONS:
            if index < len(args) and not args[index].startswith("-"):
                index += 1
        else:
            return None
    return found


def without_launch_prompt(args: list[str]) -> list[str]:
    index = prompt_arg_index(args)
    if index is None:
        return list(args)
    return [*args[:index], *args[index + 1 :]]


def handoff_session_args(
    args: list[str],
    session_id: str,
    model_override: str | None = None,
    effort_override: str | None = None,
    notice: str | None = None,
) -> list[str]:
    launch_args = resume_session_args(
        args,
        session_id,
        model_override,
        effort_override,
    )
    if transcript_size(session_transcript_path(session_id)) <= 0:
        # No transcript: nothing was in flight, and the selector is the last pair.
        return [*launch_args[:-2], "--session-id", session_id]
    # The prompt it was launched with is already in the transcript, and a second
    # positional beside the notice makes the CLI submit neither.
    launch_args = without_launch_prompt(launch_args)
    if notice:
        return [*launch_args, notice]
    return launch_args


def session_owners(session_id: str) -> list[tuple[str, str]] | None:
    """The (account, organization) ids that owned the session and every session it was copied
    from, the current owner last; None when any of them cannot be read."""
    owners: list[tuple[str, str]] = []
    pending, seen = [session_id], set()
    while pending:
        current = pending.pop()
        if current in seen:
            continue
        seen.add(current)
        transcript = session_transcript_path(current)
        try:
            lines = transcript.read_text(errors="replace").splitlines() if transcript else []
        except OSError:
            return None
        found = []
        for line in lines:
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if not isinstance(row, dict):
                continue
            if row.get("type") == "session-owner":
                # One with no "via" is from a Claude Code that moved a session between
                # accounts without recording it, so it does not say who else owned it.
                owner = (row.get("accountUuid"), row.get("organizationUuid"))
                if not (row.get("via") and all(owner)):
                    return None
                found.append(owner)
            # Each way Claude Code copies a session names the original in its own field.
            origins = {
                row.get("session_id"),
                row.get("requestSessionId"),
                (row.get("forkedFrom") or {}).get("sessionId"),
            }
            if row.get("type") == "derived-from":
                origins.update(source.get("id") for source in row.get("sessions", []))
            pending.extend(origins - {None, ""} - seen)
        if not found:
            return None
        owners = found + owners
    return owners


def may_copy(owners: list[tuple[str, str]] | None, target_org: str) -> bool:
    """A session is copied within its own organization, and to a Max account from any team or Max
    account this machine knows; one that ever ran on a Max account is never copied to a team."""
    if not owners or not target_org:
        return False
    org_types = {
        entry.get("org_uuid"): entry.get("org_type")
        for entry in accounts.load_blobs().get("accounts", {}).values()
    }
    others = {org for _, org in owners} - {target_org}
    return not others or (
        org_types.get(target_org) == "claude_max"
        and all(org_types.get(org) in {"claude_team", "claude_max"} for org in others)
    )


def owns_session(profile: str, transcript: Path) -> bool:
    """Whether the profile's account is the session's latest owner, whoever owned it before."""
    try:
        account = json.loads((Path(profile) / ".claude.json").read_text())["oauthAccount"]
        lines = transcript.read_text(errors="replace").splitlines()
        rows = (json.loads(line) for line in reversed(lines) if '"session-owner"' in line)
        owner = next(row for row in rows if row.get("type") == "session-owner")
        return (owner["accountUuid"], owner["organizationUuid"]) == (
            account["accountUuid"],
            account["organizationUuid"],
        )
    except (OSError, ValueError, LookupError, TypeError, StopIteration):
        return False


def copy_session(session_id: str, env: dict[str, str]) -> str | None:
    """Copy the session to the account in `env`, as print mode can and an interactive resume
    cannot without a person. /color calls no model; a hook here would act for a turn never run."""
    copy_id = str(uuid.uuid4())
    try:
        subprocess.run(
            [
                claude_binary(),
                "--print",
                "--settings",
                '{"disableAllHooks": true}',
                "--strict-mcp-config",
                "--allow-account-switch",
                "--fork-session",
                "--session-id",
                copy_id,
                "--resume",
                session_id,
                "/color default",
            ],
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=COPY_TIMEOUT_S,
            check=True,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        accounts.log_line(f"could not copy session {session_id}: {exc!r}", echo=False)
        # A part-written copy would be the lane's newest transcript, which its next launch resumes.
        if partial := session_transcript_path(copy_id):
            partial.unlink(missing_ok=True)
        return None
    return copy_id if transcript_size(session_transcript_path(copy_id)) > 0 else None


def lane_brief() -> str | None:
    """The brief of the unattended lane this router runs in, if it runs in one."""
    try:
        return (Path(os.environ["PHOTON_HANDOFF_DIR"]) / "brief.md").read_text().strip() or None
    except (KeyError, OSError):
        return None


def lane_at_work() -> bool:
    """Whether this router runs a lane that has not reported: one that has needs no more turns."""
    if lane_brief() is None:
        return False
    return not remote_jobs.report_status(Path(os.environ["PHOTON_HANDOFF_DIR"]) / remote_jobs.REPORT_FILE)


def account_move_args(
    args: list[str], session_id: str | None, selected: dict, env: dict[str, str]
) -> tuple[list[str], str | None]:
    """The launch args and session id for a resume on an account that does not own the session,
    where Claude Code would stop at a question: a copy where one is allowed, else a lane from its
    brief. Anything else resumes as it is, and the question waits for a person."""
    transcript = session_transcript_path(session_id)
    if option_value(args, "--resume", "-r") != session_id or transcript_size(transcript) <= 0:
        return args, session_id
    if owns_session(selected["profile"], transcript):
        return args, session_id
    prompt_index = prompt_arg_index(args)
    said = args[prompt_index] if prompt_index is not None else ""
    said = re.sub(".*?".join(map(re.escape, RESUME_HINT.format(runs="\n").split("\n"))), "", said)
    kept = resume_session_args(without_launch_prompt(args), session_id)
    if may_copy(session_owners(session_id), selected["org_uuid"]):
        copy_id = copy_session(session_id, env)
        if copy_id is None:
            return args, session_id
        # A quiet move has no prompt and nothing in flight, so it stays quiet.
        copied = COPIED_NOTICE.format(old=session_id, dir=transcript.with_suffix(""))
        return [*kept[:-1], copy_id, *([f"{said} {copied}"] if said else [])], copy_id
    brief = lane_brief()
    if brief is None:
        return args, session_id
    fresh_id = str(uuid.uuid4())
    handoff_dir = os.environ["PHOTON_HANDOFF_DIR"]
    fresh = FRESH_NOTICE.format(handoff_dir=handoff_dir)
    if remote_jobs.report_status(Path(handoff_dir) / remote_jobs.REPORT_FILE):
        prompt = f"{fresh} {REPORTED_NOTICE} {said or WAIT_IF_IDLE}"
    else:
        prompt = f"{fresh} {said.replace(WAIT_IF_IDLE, '')}\n\n{brief}"
    return [*kept[:-2], "--session-id", fresh_id, prompt], fresh_id


def local_clock(epoch: float) -> str:
    moment = datetime.fromtimestamp(epoch).astimezone()
    clock = f"{moment.strftime('%-I:%M')}{moment.strftime('%p').lower()} {moment.strftime('%Z')}"
    if moment.date() == datetime.now().date():
        return clock
    return f"{clock} on {moment.strftime('%a %-d %b')}"


def hold_notice(held_from: float, held_to: float, reason: str) -> str:
    return HOLD_NOTICE.format(
        start=local_clock(held_from),
        end=local_clock(held_to),
        reason=reason,
    )


def hold_reason(limit_kind: str | None) -> str:
    return HANDOFF_REASONS.get(limit_kind or "", HOLD_LAUNCH_REASON)


def first_route(family: str, lease_pid: int | None) -> tuple[dict, str | None] | None:
    """The account to launch on, and the model override a Fable session needs
    when only general headroom is left."""
    selected = accounts.select_profile(
        require_fable=family == "fable",
        lease_pid=lease_pid,
    )
    if selected is not None:
        return selected, None
    if family != "fable":
        return None
    selected = accounts.select_profile(
        require_fable=False,
        prefer_fable=False,
        lease_pid=lease_pid,
    )
    if selected is None:
        return None
    return selected, os.environ.get(
        "ACCOUNTS_FABLE_FALLBACK_MODEL",
        FABLE_FALLBACK_MODEL,
    )


def hold_wake_at(family: str, now: float) -> float:
    """Never sleep past the recheck interval: once a five-hour reset slips into the
    past on a row the poll has not advanced, the soonest moment left is the weekly
    one, days out."""
    reset = accounts.next_routable_at(require_fable=family == "fable", now_ts=now)
    recheck = now + HOLD_RECHECK_S
    if reset is None:
        return recheck
    return min(reset + HOLD_MARGIN_S, recheck)


def sleep_until(wake_at: float) -> None:
    while True:
        remaining = wake_at - time.time()
        if remaining <= 0:
            return
        time.sleep(min(HOLD_SLICE_S, remaining))


def refresh_board() -> None:
    try:
        accounts.poll_and_write_snapshot()
    except (accounts.AccountsError, OSError) as exc:
        # A failed poll leaves the last board, which the hold can still read.
        print(f"accounts: board refresh skipped ({exc})", file=sys.stderr)


def write_router_state(state_path: Path, state: dict) -> None:
    state_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    temp = state_path.with_suffix(".tmp")
    with open(os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as handle:
        handle.write(json.dumps(state, sort_keys=True) + "\n")
    os.replace(temp, state_path)


def working_directory() -> str | None:
    """None once the directory has been removed: Claude will not start in one."""
    try:
        return os.getcwd()
    except FileNotFoundError:
        return None


def removed_directory_notice(session_id: str | None) -> str:
    notice = (
        "accounts: the working directory was removed, and Claude will not start"
        " in a removed one."
    )
    if session_transcript_path(session_id) is None:
        return f"{notice} Start it again from an existing directory."
    return (
        f"{notice} The session is saved: resume it with `claude --resume {session_id}`"
        " from an existing directory."
    )


def hold_for_route(
    family: str,
    lease_pid: int | None,
    state_path: Path,
    state: dict,
    reason: str,
) -> tuple[dict, str | None, float] | None:
    """Wait for a window to reset and route again; None when Ctrl-C ends the hold,
    or when its directory is removed, since nothing can resume there.
    Returns the route and when the hold began."""
    held_from = time.time()
    route = None
    while True:
        cwd = working_directory()
        if cwd is None:
            print(removed_directory_notice(state.get("session_id")), file=sys.stderr)
            return None
        if route is not None:
            return route[0], route[1], held_from
        try:
            wake_at = hold_wake_at(family, time.time())
            write_router_state(
                state_path,
                {**state, "cwd": cwd, "held_until": int(wake_at), "held_reason": reason},
            )
            print(
                f"accounts: no account has quota left ({reason}); holding until"
                f" {local_clock(wake_at)}, then resuming. Ctrl-C ends the hold.",
                file=sys.stderr,
            )
            sleep_until(wake_at)
            refresh_board()
            route = first_route(family, lease_pid)
        except KeyboardInterrupt:
            print("accounts: hold ended by Ctrl-C.", file=sys.stderr)
            return None


def move_record(handoff_times: list[int]) -> dict:
    """How many times this router moved its session, and when it made the last of those moves."""
    return {"handoffs": len(handoff_times), "handoff_times": handoff_times[-HANDOFF_TIMES_KEPT:]}


def seed_router_state(
    state_path: Path,
    handoff_times: list[int],
    session_id: str | None,
    cwd: str,
) -> None:
    """The child's statusline rewrites this file on every render, but the jobs
    publisher reads it to tell a live router from a dead one, so it has to exist
    from launch rather than from the child's first render."""
    state = {"cwd": cwd, **move_record(handoff_times)}
    if session_id:
        state["session_id"] = session_id
    write_router_state(state_path, state)


def record_limit_kind(record: dict) -> str | None:
    if (
        record.get("type") != "assistant"
        or record.get("isApiErrorMessage") is not True
        or record.get("apiErrorStatus") != 429
        or record.get("error") != "rate_limit"
    ):
        return None
    content = (record.get("message") or {}).get("content") or []
    for block in content:
        if not isinstance(block, dict) or block.get("type") != "text":
            continue
        text = str(block.get("text") or "")
        if FABLE_LIMIT_TEXT in text:
            return "fable"
        if SESSION_LIMIT_TEXT in text:
            return "session"
    return None


def record_timestamp(record: dict) -> float | None:
    value = record.get("timestamp")
    if not isinstance(value, str):
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def read_new_session_limit(
    path: Path,
    offset: int,
    *,
    not_before: float | None = None,
) -> tuple[str | None, int]:
    try:
        with path.open("rb") as transcript:
            transcript.seek(min(offset, path.stat().st_size))
            next_offset = transcript.tell()
            while True:
                record_offset = transcript.tell()
                line = transcript.readline()
                if not line:
                    return None, next_offset
                if not line.endswith(b"\n"):
                    return None, record_offset
                next_offset = transcript.tell()
                try:
                    record = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(record, dict):
                    continue
                limit_kind = record_limit_kind(record)
                if limit_kind is None:
                    continue
                timestamp = record_timestamp(record)
                if not_before is None or (
                    timestamp is not None and timestamp >= not_before
                ):
                    return limit_kind, next_offset
    except OSError:
        return None, offset


def mark_detected_limit(selected: dict, limit_kind: str) -> None:
    marker = (
        accounts.mark_fable_limit
        if limit_kind == "fable"
        else accounts.mark_session_limit
    )
    marker(selected["email"], selected["org_uuid"])


def session_limit_route(
    selected: dict,
    current_family: str,
    limit_kind: str,
    router_pid: int,
    to_last_resort: bool = True,
) -> tuple[dict, str | None] | None:
    if limit_kind == "fable" and current_family != "fable":
        return None
    next_profile = accounts.select_profile(
        avoid_labels={selected["label"]},
        require_fable=current_family == "fable",
        lease_pid=router_pid,
        to_last_resort=to_last_resort,
    )
    if (
        next_profile is not None
        and next_profile["label"] != selected["label"]
    ):
        return next_profile, None
    if current_family != "fable":
        return None
    fallback_model = os.environ.get(
        "ACCOUNTS_FABLE_FALLBACK_MODEL",
        FABLE_FALLBACK_MODEL,
    )
    next_profile = accounts.select_profile(
        avoid_labels={selected["label"]},
        require_fable=False,
        prefer_fable=False,
        lease_pid=router_pid,
        to_last_resort=to_last_resort,
    )
    if (
        next_profile is not None
        and next_profile["label"] == selected["label"]
    ):
        next_profile = None
    if (
        next_profile is None
        and limit_kind == "fable"
        and not accounts.profile_general_exhausted(selected["label"])
    ):
        next_profile = accounts.select_profile(
            require_fable=False,
            prefer_fable=False,
            lease_pid=router_pid,
            force_label=selected["label"],
        )
    if next_profile is None:
        return None
    return next_profile, fallback_model


def hard_limit_kind_for(label: str, current_family: str) -> str | None:
    """General models do not consume the separate Fable window."""
    if accounts.profile_session_limit_reached(label):
        return "session"
    if current_family == "fable" and accounts.profile_fable_limit_reached(label):
        return "fable"
    return None


def set_synchronized_output(enabled: bool) -> bool:
    if not sys.stdout.isatty():
        return False
    try:
        os.write(
            sys.stdout.fileno(),
            SYNC_OUTPUT_ON if enabled else SYNC_OUTPUT_OFF,
        )
    except OSError:
        return False
    return True


def route_unchanged(
    selected: dict,
    next_profile: dict,
    current_model: str | None,
    next_model: str | None,
    model_override: str | None,
    next_override: str | None,
) -> bool:
    return (
        next_profile["label"] == selected["label"]
        and next_model == current_model
        and next_override == model_override
    )


def falls_back_in_process(
    selected: dict,
    next_profile: dict,
    next_model: str | None,
    in_process_fallback: str | None,
) -> bool:
    return (
        in_process_fallback is not None
        and next_profile["label"] == selected["label"]
        and next_model == in_process_fallback
    )


def returns_to_fable_in_process(
    selected: dict,
    next_profile: dict,
    next_model: str | None,
    current_model: str | None,
    in_process_fallback: str | None,
) -> bool:
    # A child sitting on its own --fallback-model retries fable at the start of
    # every turn, so the same account needs no restart; a pinned model still does.
    return (
        in_process_fallback is not None
        and current_model == in_process_fallback
        and next_profile["label"] == selected["label"]
        and next_model == "fable"
    )


def clear_screen() -> bool:
    if not sys.stdout.isatty():
        return False
    try:
        os.write(sys.stdout.fileno(), CLEAR_SCREEN)
    except OSError:
        return False
    return True


def terminal_mode() -> list | None:
    """The terminal's mode before Claude puts it in raw mode, for a hard stop to put back."""
    if not sys.stdin.isatty():
        return None
    return termios.tcgetattr(sys.stdin.fileno())


def restore_terminal(tty_mode: list | None) -> None:
    if tty_mode is not None:
        termios.tcsetattr(sys.stdin.fileno(), termios.TCSADRAIN, tty_mode)
    if not sys.stdout.isatty():
        return
    try:
        os.write(sys.stdout.fileno(), CLAUDE_EXIT_SEQUENCE)
    except OSError:
        return


def wait_for_quiet_transcript(transcript: Path | None) -> None:
    if transcript is None:
        return
    deadline = time.time() + TRANSCRIPT_QUIET_CAP_S
    while time.time() < deadline:
        try:
            idle = time.time() - transcript.stat().st_mtime
        except OSError:
            return
        if idle >= TRANSCRIPT_QUIET_S:
            return
        time.sleep(0.1)


def child_pids(pid: int) -> list[int]:
    listing = subprocess.run(
        ["ps", "-A", "-o", "pid=,ppid="], capture_output=True, text=True, check=False
    ).stdout
    return [
        int(fields[0])
        for fields in (line.split() for line in listing.splitlines())
        if len(fields) == 2 and fields[1] == str(pid)
    ]


def stdout_target(pid: int, proc: Path = Path("/proc")) -> str | None:
    if proc.is_dir():
        try:
            return os.readlink(proc / str(pid) / "fd" / "1")
        except OSError:
            return None
    # macOS has no /proc.
    listing = subprocess.run(
        ["lsof", "-a", "-p", str(pid), "-d", "1", "-Fn"],
        capture_output=True,
        text=True,
        check=False,
    ).stdout
    names = [line[1:] for line in listing.splitlines() if line.startswith("n")]
    return names[0] if names else None


def background_shells(pid: int) -> list[dict]:
    """Claude's background shells: its child processes writing to a task's output file."""
    shells = []
    for shell_pid in child_pids(pid):
        output = stdout_target(shell_pid)
        if output is None or not output.endswith(".output") or Path(output).parent.name != "tasks":
            continue
        shells.append({"pid": shell_pid, "task": Path(output).stem, "output": output})
    return shells


def stop_for_handoff(
    child: subprocess.Popen,
    transcript: Path | None,
    tty_mode: list | None,
) -> list[dict]:
    """Stop the Claude process alone and name the background shells it leaves running."""
    # Claude's own exit kills every background shell it started, so it never runs: the router lets
    # the transcript's queued lines land, kills the process outright, and restores the terminal itself.
    wait_for_quiet_transcript(transcript)
    shells = background_shells(child.pid)
    synchronized = set_synchronized_output(True)
    try:
        child.kill()
        child.wait()
        restore_terminal(tty_mode)
        clear_screen()
    finally:
        if synchronized:
            set_synchronized_output(False)
    return shells


def run_passthrough(args: list[str]) -> int:
    is_inference = any(arg in {"-p", "--print"} for arg in args)
    launch_args = (
        with_default_effort(args)
        if is_inference
        else list(args)
    )
    if os.environ.get("CLAUDE_CONFIG_DIR"):
        if not is_inference:
            return subprocess.call([claude_binary(), *launch_args])
        env = os.environ.copy()
        env.pop("CLAUDE_CODE_EFFORT_LEVEL", None)
        env.pop(ULTRACODE_ENV, None)
        if option_value(launch_args, "--effort") == ULTRACODE_EFFORT:
            env[ULTRACODE_ENV] = "1"
        return subprocess.call([claude_binary(), *launch_args], env=env)
    current_family = model_family(launch_args)
    state_path = router_state_path(os.getpid())
    route = first_route(current_family, None)
    if route is None and is_inference and accounts.hold_for_reset_enabled():
        held = hold_for_route(
            current_family, None, state_path, {}, HOLD_LAUNCH_REASON
        )
        state_path.unlink(missing_ok=True)
        if held is None:
            return 1
        route = held[:2]
    if route is None:
        selected = degraded_profile("no account has enough quota")
    else:
        selected, model_override = route
        if model_override:
            launch_args = replace_model_args(launch_args, model_override)
    if selected is None:
        return 1
    return subprocess.call(
        [claude_binary(), *launch_args],
        env=routed_environment(selected, state_path, launch_args),
    )


def run_supervised(args: list[str]) -> int:
    cwd = working_directory()
    if cwd is None:
        print(removed_directory_notice(explicit_session_id(args)), file=sys.stderr)
        return 1
    args = with_default_session_name(with_default_effort(args))
    launch_args, session_id = initial_session_args(args)
    router_pid = os.getpid()
    state_path = router_state_path(router_pid)
    interval = float(os.environ.get("ACCOUNTS_ROUTER_INTERVAL", ROUTER_INTERVAL_S))
    mode, applied_mode_generation = accounts.load_mode_snapshot()
    planned_mode_generation = applied_mode_generation
    waiting_mode_generation = None
    hard_session_limit = accounts.hard_session_limit_enabled()
    hold_for_reset = accounts.hold_for_reset_enabled()
    handoff_times: list[int] = []
    pending_since: float | None = None
    fallback_model = os.environ.get(
        "ACCOUNTS_FABLE_FALLBACK_MODEL",
        FABLE_FALLBACK_MODEL,
    )
    current_model = model_name(args)
    current_effort = option_value(args, "--effort")
    current_family = "fable" if current_model == "fable" else "general"
    # An explicit non-fable --model is a user choice fable mode must honor.
    user_pinned_model = (
        current_model
        if option_value(args, "--model") and current_family != "fable"
        else None
    )
    if mode.get("mode") == "fable" and user_pinned_model is None:
        current_model = "fable"
        current_family = "fable"
        if option_value(launch_args, "--model") != current_model:
            launch_args = replace_model_args(launch_args, current_model)
    model_override = None
    route = first_route(current_family, router_pid)
    if route is None and hold_for_reset:
        held = hold_for_route(
            current_family,
            router_pid,
            state_path,
            {"session_id": session_id},
            HOLD_LAUNCH_REASON,
        )
        if held is None:
            state_path.unlink(missing_ok=True)
            return 1
        route = held[:2]
    if route is None:
        selected = degraded_profile("no account has enough quota for this model")
    else:
        selected, model_override = route
        if model_override:
            launch_args = replace_model_args(launch_args, model_override)
            current_model = model_override
            current_family = "general"
    if selected is None:
        return 1
    os.environ.pop("ACCOUNTS_PIN", None)

    if os.environ.pop("ACCOUNTS_ROUTER_OUTPUT_FROZEN", "") == "1":
        set_synchronized_output(False)
    accounts_loaded_mtime = accounts_mtime()
    tty_mode = terminal_mode()
    stays_put, stays_put_until = None, 0.0
    rest_retry_at = 0.0
    try:
        while True:
            if waiting_mode_generation is not None:
                # Any relaunch, a wall's or a limit's too, makes the move that waited.
                applied_mode_generation = waiting_mode_generation
            state_path.unlink(missing_ok=True)
            seed_router_state(state_path, handoff_times, session_id, cwd)
            env = routed_environment(selected, state_path, launch_args)
            launch_args, moved_id = account_move_args(
                launch_args, session_id, selected, env
            )
            if moved_id != session_id:
                session_id = moved_id
                # A move before its first turn is written relaunches it from these.
                args = launch_args
                seed_router_state(state_path, handoff_times, session_id, cwd)
            accounts.upsert_session_lease(
                router_pid,
                session_id,
                selected["label"],
                current_family,
            )
            child_started_at = time.time()
            watched_session_id = session_id
            transcript_path = session_transcript_path(watched_session_id)
            transcript_offset = transcript_size(transcript_path)
            transcript_not_before = (
                child_started_at if transcript_path is None else None
            )
            # The fallback the child carries; a rendered one is never a user pin,
            # and a limit on this child routes against its fable primary.
            in_process_fallback = None
            child_args = list(launch_args)
            if (
                current_family == "fable"
                and option_value(launch_args, "--fallback-model") is None
            ):
                in_process_fallback = fallback_model
                # In front, so the session selector stays last for the relaunch.
                child_args = ["--fallback-model", fallback_model, *launch_args]
            child = subprocess.Popen([claude_binary(), *child_args], env=env)
            last_heartbeat = time.monotonic()
            handoff = False
            limit_route = None
            limit_rejected = None
            while child.poll() is None:
                try:
                    time.sleep(interval)
                except KeyboardInterrupt:
                    continue
                accounts_loaded_mtime = reload_accounts_on_install(accounts_loaded_mtime)
                state = read_router_state(state_path)
                session_id = state.get("session_id") or session_id
                if session_id != watched_session_id:
                    watched_session_id = session_id
                    transcript_path = session_transcript_path(watched_session_id)
                    transcript_offset = 0
                    transcript_not_before = child_started_at
                elif transcript_path is None:
                    transcript_path = session_transcript_path(watched_session_id)
                rendered_model = state.get("model")
                if rendered_model:
                    mapped_model = model_name(args, rendered_model)
                    if (
                        current_model is not None
                        and mapped_model
                        and mapped_model != current_model
                    ):
                        if mapped_model == in_process_fallback:
                            model_override = in_process_fallback
                        else:
                            # A live /model switch: pin the user's non-fable
                            # choice so fable mode stops reasserting over it.
                            user_pinned_model = (
                                mapped_model if mapped_model != "fable" else None
                            )
                            model_override = None
                    current_model = mapped_model
                    current_family = (
                        "fable" if current_model == "fable" else "general"
                    )
                    if current_family == "fable":
                        # A child that reached fable after launch carries no
                        # --fallback-model, but its own fable decline still
                        # substitutes a model in place, so a restart is waste.
                        in_process_fallback = fallback_model
                    if (
                        model_override
                        and current_model
                        and current_model != model_override
                    ):
                        model_override = None
                rendered_effort = state.get("effort")
                if isinstance(rendered_effort, str) and rendered_effort:
                    current_effort = rendered_effort
                if transcript_path is not None:
                    detected_limit, transcript_offset = read_new_session_limit(
                        transcript_path,
                        transcript_offset,
                        not_before=transcript_not_before,
                    )
                    if detected_limit is not None and limit_rejected is None:
                        limit_rejected = detected_limit
                        mark_detected_limit(selected, detected_limit)
                if not accounts.account_stored(selected["label"]):
                    # A forgotten account's login is gone; waiting out workflows is moot.
                    hard_limit_kind = "removed"
                elif hard_session_limit:
                    hard_limit_kind = hard_limit_kind_for(selected["label"], current_family)
                else:
                    hard_limit_kind = None
                if hard_limit_kind == "fable" and in_process_fallback:
                    hard_limit_kind = None
                hard_limit_reached = hard_limit_kind is not None
                limit_family = "fable" if in_process_fallback else current_family
                rests_at_wall = False
                directory_removed = working_directory() is None
                # A pick that cannot be followed must not move the session's lease.
                plan_lease_pid = None if directory_removed else router_pid
                if directory_removed:
                    # Claude will not start in a removed directory, and no other one
                    # is the session's own, so no account can take the session.
                    limit_route = None
                    if limit_rejected == "fable" and in_process_fallback:
                        # The child crosses its fable wall itself.
                        limit_rejected = None
                elif hard_limit_reached:
                    if (
                        hard_limit_kind == "session"
                        and not limit_rejected
                        and at_rest(transcript_path)
                        and accounts.last_resort_patterns()
                    ):
                        # It needs no quota until its next turn, so it neither takes the last resort nor
                        # stops to hold: it stays open, where a message can still start that turn.
                        limit_route = None
                        if time.monotonic() >= rest_retry_at:
                            rest_retry_at = time.monotonic() + REST_RETRY_S
                            limit_route = session_limit_route(
                                selected, limit_family, hard_limit_kind, router_pid, to_last_resort=False
                            )
                        rests_at_wall = limit_route is None
                    else:
                        limit_route = session_limit_route(
                            selected,
                            limit_family,
                            hard_limit_kind,
                            router_pid,
                        )
                elif limit_rejected:
                    limit_route = session_limit_route(
                        selected,
                        limit_family,
                        limit_rejected,
                        router_pid,
                    )
                now = time.monotonic()
                if now - last_heartbeat >= LEASE_HEARTBEAT_S:
                    accounts.upsert_session_lease(
                        router_pid,
                        session_id,
                        selected["label"],
                        current_family,
                    )
                    last_heartbeat = now
                if rests_at_wall:
                    continue
                if hard_limit_reached and (not session_id or limit_route is None):
                    if not hold_for_reset and os.environ.get("ACCOUNTS_STRICT_QUOTA") != "1":
                        continue
                    left_running = stop_for_handoff(child, transcript_path, tty_mode)
                    if hold_for_reset and session_id:
                        held = hold_for_route(
                            limit_family,
                            router_pid,
                            state_path,
                            {
                                **read_router_state(state_path),
                                "session_id": session_id,
                                **move_record(handoff_times),
                            },
                            hold_reason(hard_limit_kind),
                        )
                        if held is None:
                            return 1
                        next_profile, next_override, held_from = held
                        brief_prompt, brief_model = take_handoff_brief(session_id)
                        next_model = brief_model or next_override or current_model
                        launch_args = handoff_session_args(
                            args,
                            session_id,
                            next_model,
                            current_effort,
                            relaunch_message(
                                hold_notice(held_from, time.time(), hold_reason(hard_limit_kind))
                                + last_resort_ask(next_profile["label"]),
                                brief_prompt,
                                in_flight_workflows(session_id),
                                left_running,
                            ),
                        )
                        selected = next_profile
                        model_override = next_override
                        current_model = next_model
                        current_family = (
                            model_family(["--model", next_model])
                            if next_model
                            else current_family
                        )
                        handoff_times.append(int(time.time()))
                        handoff = True
                        break
                    if directory_removed:
                        print(removed_directory_notice(session_id), file=sys.stderr)
                        return 1
                    # The stop is a cost guard, not a routing failure: continuing
                    # past a plan wall bills overage, which is the user's call.
                    print(
                        f"accounts: hard {hard_limit_kind} limit reached; no safe account is available."
                        " The session is saved — resume it when a window resets, or set"
                        " ACCOUNTS_HARD_SESSION_LIMIT=0 to continue now and bill the overage.",
                        file=sys.stderr,
                    )
                    return 1
                if not session_id:
                    continue
                # A mode change counts as applied only once its move is made or
                # declined, so a move waiting on a Workflow is still planned next tick.
                move_generation = applied_mode_generation
                quiet_move = False
                returning = False
                if hard_limit_reached:
                    next_profile, next_override = limit_route
                    next_model = next_override or current_model
                elif limit_rejected:
                    if limit_route is None:
                        continue
                    next_profile, next_override = limit_route
                    next_model = next_override or current_model
                else:
                    mode, mode_generation = accounts.load_mode_snapshot()
                    mode_changed = mode_generation != applied_mode_generation
                    newly_seen = mode_generation != planned_mode_generation
                    if mode_changed:
                        planned_mode_generation = mode_generation
                        if newly_seen:
                            # Each mode change gets its own wait for the work in flight.
                            pending_since = None
                    waiting_mode_generation = None
                    if mode_changed and mode.get("mode") == "fable":
                        if newly_seen:
                            # Fable mode overrides a pin once; a /model switch
                            # made while its move is pending still wins.
                            user_pinned_model = None
                        elif user_pinned_model is not None:
                            applied_mode_generation = mode_generation
                            continue
                        next_profile = accounts.select_profile(
                            require_fable=True,
                            lease_pid=plan_lease_pid,
                        )
                        if next_profile is None:
                            next_model = os.environ.get(
                                "ACCOUNTS_FABLE_FALLBACK_MODEL",
                                FABLE_FALLBACK_MODEL,
                            )
                            next_override = next_model
                            next_profile = accounts.select_profile(
                                require_fable=False,
                                prefer_fable=False,
                                lease_pid=plan_lease_pid,
                            )
                        else:
                            next_model = "fable"
                            next_override = None
                        if next_profile is None:
                            continue
                        if route_unchanged(
                            selected,
                            next_profile,
                            current_model,
                            next_model,
                            model_override,
                            next_override,
                        ) or returns_to_fable_in_process(
                            selected,
                            next_profile,
                            next_model,
                            current_model,
                            in_process_fallback,
                        ):
                            applied_mode_generation = mode_generation
                            continue
                    elif mode_changed and mode.get("mode") == "set":
                        # auto is not here: it places new sessions and moves no running one.
                        next_model = model_override or current_model
                        next_override = model_override
                        next_profile = accounts.select_profile(
                            require_fable=current_family == "fable",
                            lease_pid=plan_lease_pid,
                        )
                        if next_profile is None and current_family == "fable":
                            next_model = os.environ.get(
                                "ACCOUNTS_FABLE_FALLBACK_MODEL",
                                FABLE_FALLBACK_MODEL,
                            )
                            next_override = next_model
                            next_profile = accounts.select_profile(
                                require_fable=False,
                                prefer_fable=False,
                                lease_pid=plan_lease_pid,
                            )
                        if next_profile is None:
                            continue
                        if route_unchanged(
                            selected,
                            next_profile,
                            current_model,
                            next_model,
                            model_override,
                            next_override,
                        ):
                            applied_mode_generation = mode_generation
                            continue
                    elif (
                        mode.get("mode") != "set"
                        and lane_at_work()
                        and at_rest(transcript_path)
                        and time.monotonic() >= rest_retry_at
                        and accounts.last_resort_return_due(selected["label"])
                        and not background_shells(child.pid)
                        and not in_flight_workflows(session_id)
                    ):
                        # The one move made only because another account opened up: the last resort is
                        # left as soon as it can be, while nothing the stop would kill is running.
                        rest_retry_at = time.monotonic() + REST_RETRY_S
                        next_profile = accounts.select_profile(
                            avoid_labels={selected["label"]},
                            require_fable=current_family == "fable",
                            lease_pid=plan_lease_pid,
                            depart_from=selected["label"],
                            room_per_session=accounts.RETURN_ROOM_PER_SESSION,
                        )
                        if next_profile is None or not at_rest(transcript_path):
                            # No account has room for it, or a turn began while one was being picked.
                            continue
                        returning = True
                        next_model = model_override or current_model
                        next_override = model_override
                    elif (
                        mode.get("mode") == "fable"
                        and current_family != "fable"
                        and user_pinned_model is None
                    ):
                        next_profile = accounts.select_profile(
                            require_fable=True,
                            lease_pid=plan_lease_pid,
                        )
                        if next_profile is None:
                            continue
                        # A fable pick ignores the rate axes, so the best fable
                        # target can be the account departure just pushed us off.
                        if accounts.profile_near_wall(next_profile["label"]):
                            continue
                        next_model = "fable"
                        next_override = None
                        if returns_to_fable_in_process(
                            selected,
                            next_profile,
                            next_model,
                            current_model,
                            in_process_fallback,
                        ):
                            continue
                    elif current_family == "fable":
                        # The target is chosen under the lease lock, so a crowd
                        # leaving one wall together spreads instead of following itself.
                        next_profile = accounts.select_profile(
                            avoid_labels={selected["label"]},
                            require_fable=True,
                            lease_pid=plan_lease_pid,
                            depart_from=selected["label"],
                        )
                        if next_profile is not None:
                            next_model = "fable"
                            next_override = None
                        elif (
                            in_process_fallback is None
                            and accounts.profile_fable_exhausted(selected["label"])
                        ):
                            next_model = os.environ.get(
                                "ACCOUNTS_FABLE_FALLBACK_MODEL",
                                FABLE_FALLBACK_MODEL,
                            )
                            next_override = next_model
                            next_profile = accounts.select_profile(
                                require_fable=False,
                                prefer_fable=False,
                                lease_pid=plan_lease_pid,
                            )
                            if next_profile is None:
                                continue
                        else:
                            continue
                    elif (
                        mode.get("mode") == "set"
                        and mode.get("label")
                        and mode.get("label") != selected["label"]
                    ):
                        target = accounts.handoff_target(
                            selected["label"],
                            require_fable=False,
                        )
                        if not target:
                            continue
                        next_model = model_override or current_model
                        next_override = model_override
                        next_profile = accounts.select_profile(
                            avoid_labels={selected["label"]},
                            require_fable=current_family == "fable",
                            lease_pid=plan_lease_pid,
                        )
                        if next_profile is None or next_profile["label"] != target:
                            continue
                    elif mode.get("mode") == "auto" and accounts.profile_near_wall(
                        selected["label"]
                    ):
                        # Fable has its own departure trigger above; general work
                        # had none, so an auto session rode its account to a hard
                        # 429 with idle accounts on the board.
                        next_profile = accounts.select_profile(
                            avoid_labels={selected["label"]},
                            require_fable=False,
                            lease_pid=plan_lease_pid,
                            depart_from=selected["label"],
                            margin_pct=accounts.HANDOFF_MARGIN_PCT,
                        )
                        if next_profile is None:
                            continue
                        next_model = model_override or current_model
                        next_override = model_override
                    elif (
                        mode.get("mode") == "auto"
                        and cache_cold(session_id, time.time())
                        and accounts.rehome_wanted(selected["label"])
                        and not background_shells(child.pid)
                        and not in_flight_workflows(session_id)
                        and not (session_id == stays_put and time.monotonic() < stays_put_until)
                    ):
                        # A session idle past its cache rebuilds its context on resume wherever it
                        # runs, so it leaves an account that is out for the day, quietly: a notice would
                        # be a prompt, and a prompt is the rebuild the move otherwise never pays.
                        next_profile = accounts.select_profile(
                            avoid_labels={selected["label"]},
                            require_fable=False,
                            lease_pid=plan_lease_pid,
                            depart_from=selected["label"],
                        )
                        if next_profile is None:
                            continue
                        if not may_copy(session_owners(session_id), next_profile["org_uuid"]):
                            # It would start over or stop at a question, for a move nobody needs.
                            stays_put = session_id
                            stays_put_until = time.monotonic() + QUIET_MOVE_RETRY_S
                            continue
                        quiet_move = True
                        next_model = model_override or current_model
                        next_override = model_override
                    else:
                        continue
                    move_generation = mode_generation
                if falls_back_in_process(
                    selected,
                    next_profile,
                    next_model,
                    in_process_fallback,
                ):
                    # The child carries --fallback-model: the same account's
                    # fable wall is crossed in place, and fable retried each turn.
                    limit_rejected = None
                    limit_route = None
                    model_override = next_override
                    current_model = next_model
                    current_family = "general"
                    applied_mode_generation = move_generation
                    continue
                if directory_removed:
                    # A planned move cannot relaunch the session; the child works on.
                    continue
                moved_by = hard_limit_kind if hard_limit_reached else limit_rejected
                in_flight = in_flight_workflows(session_id)
                if moved_by is None and in_flight:
                    # A planned move can wait for the work the stop would kill.
                    pending_since = pending_since or time.time()
                    if time.time() - pending_since < handoff_grace_s():
                        waiting_mode_generation = move_generation
                        write_router_state(
                            state_path,
                            {
                                **read_router_state(state_path),
                                "pending_handoff": {
                                    "to": next_profile["label"],
                                    "since": pending_since,
                                    "in_flight": [run["run_id"] for run in in_flight],
                                },
                            },
                        )
                        continue
                pending_since = None
                applied_mode_generation = move_generation
                left_running = stop_for_handoff(child, transcript_path, tty_mode)
                if working_directory() is None:
                    print(removed_directory_notice(session_id), file=sys.stderr)
                    return 1
                brief_prompt, brief_model = take_handoff_brief(session_id)
                next_model = brief_model or next_model
                launch_args = handoff_session_args(
                    args,
                    session_id,
                    next_model,
                    current_effort,
                    relaunch_message(
                        handoff_notice(
                            selected["label"],
                            next_profile["label"],
                            "returned" if returning else moved_by,
                        )
                        if accounts.handoff_notice_enabled() and not quiet_move
                        else None,
                        brief_prompt,
                        in_flight,
                        left_running,
                    ),
                )
                selected = next_profile
                model_override = next_override
                current_model = next_model
                current_family = (
                    model_family(["--model", next_model])
                    if next_model
                    else current_family
                )
                handoff_times.append(int(time.time()))
                handoff = True
                break
            if not handoff:
                state = read_router_state(state_path)
                session_id = state.get("session_id") or session_id
                if session_id != watched_session_id:
                    watched_session_id = session_id
                    transcript_path = session_transcript_path(watched_session_id)
                    transcript_offset = 0
                    transcript_not_before = child_started_at
                elif transcript_path is None:
                    transcript_path = session_transcript_path(watched_session_id)
                rendered_model = state.get("model")
                if rendered_model:
                    mapped_model = model_name(args, rendered_model)
                    if (
                        current_model is not None
                        and mapped_model
                        and mapped_model != current_model
                    ):
                        if mapped_model == in_process_fallback:
                            model_override = in_process_fallback
                        else:
                            user_pinned_model = (
                                mapped_model if mapped_model != "fable" else None
                            )
                            model_override = None
                    current_model = mapped_model
                    current_family = (
                        "fable" if current_model == "fable" else "general"
                    )
                rendered_effort = state.get("effort")
                if isinstance(rendered_effort, str) and rendered_effort:
                    current_effort = rendered_effort
                if transcript_path is not None:
                    detected_limit, transcript_offset = read_new_session_limit(
                        transcript_path,
                        transcript_offset,
                        not_before=transcript_not_before,
                    )
                    if detected_limit is not None and limit_rejected is None:
                        limit_rejected = detected_limit
                        mark_detected_limit(selected, detected_limit)
                directory_removed = working_directory() is None
                if directory_removed and limit_rejected == "fable" and in_process_fallback:
                    # The child crossed its fable wall itself; no move was due.
                    limit_rejected = None
                if limit_rejected:
                    limit_route = session_limit_route(
                        selected,
                        "fable" if in_process_fallback else current_family,
                        limit_rejected,
                        router_pid,
                    )
                if not limit_rejected or limit_route is None:
                    return child.wait()
                if directory_removed:
                    print(removed_directory_notice(session_id), file=sys.stderr)
                    return 1
                next_profile, next_override = limit_route
                brief_prompt, brief_model = take_handoff_brief(session_id)
                next_model = brief_model or next_override or current_model
                launch_args = handoff_session_args(
                    args,
                    session_id,
                    next_model,
                    current_effort,
                    relaunch_message(
                        handoff_notice(
                            selected["label"], next_profile["label"], limit_rejected
                        )
                        if accounts.handoff_notice_enabled()
                        else None,
                        brief_prompt,
                        in_flight_workflows(session_id),
                    ),
                )
                selected = next_profile
                model_override = next_override
                current_model = next_model
                current_family = (
                    model_family(["--model", next_model])
                    if next_model
                    else current_family
                )
                handoff_times.append(int(time.time()))
                handoff = True
    finally:
        accounts.remove_session_lease(router_pid)
        state_path.unlink(missing_ok=True)


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if started_by_a_router():
        # Whatever led a router here, the process it started becomes the Claude it will stop.
        binary = claude_binary()
        os.execv(binary, [binary, *args])
    if not is_interactive(args):
        return run_passthrough(args)
    return run_supervised(args)


if __name__ == "__main__":
    raise SystemExit(main())
