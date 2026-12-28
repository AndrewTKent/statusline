#!/usr/bin/env python3
"""accounts — Claude Code multi-account router and headroom board.

Interactive sessions use one native CLAUDE_CONFIG_DIR profile per account.
Credentials and entitlement caches stay isolated while projects, skills, settings,
and transcript state are shared. A supervisor routes each exact session by
reset-aware headroom and resumes it under another profile before quota exhaustion.

The setup-token vault remains separate for headless remote jobs.

Router commands:
  set LABEL       force every supervised session onto LABEL
  auto            route each new session to the freshest account; running ones stay
  fable           run supervised sessions on Fable when headroom is available
  status / ls     mode + per-account 5h/7d/fable headroom, ⚠login flags
  poll / refresh  refresh the usage board / re-auth stale accounts (no browser)
  mint / tokens   mint a long-lived token for an account / list minted tokens
  sync            converge the minted-token vault with the sync host
  pick-env        emit env exports for the best routable account
  lead            where new work goes now: claude LABEL, codex LABEL or none
  move LABEL      move an account to (--to HOST) or from (--from HOST) another machine
  login --box HOST LABEL     log a box in to LABEL on its own, with a fresh /login there
  register LABEL  record the login in LABEL's profile as that account (login --box runs it)
  export / import / forget   the pieces move is built from; export and import run only under move
"""

from __future__ import annotations

import argparse
import calendar
import copy
import fcntl
import fnmatch
import getpass
import hashlib
import hmac
import json
import math
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import codex_accounts
import lane_ownership
import remote_boards

HOME = Path.home()
LIVE_SERVICE = "Claude Code-credentials"
LOCK_PATH = HOME / ".claude" / "accounts.lock"
RESETS_PATH = HOME / ".claude" / "account-resets.json"
SESSION_LIMITS_PATH = HOME / ".accounts" / "session-limits.json"
SNAPSHOT_PATH = HOME / ".accounts" / "statusline-snapshot.json"
WATCH_LOCK_PATH = HOME / ".accounts" / "watch.lock"
MIN_WATCH_INTERVAL = 10.0
PANE_PINS_PATH = HOME / ".accounts" / "pane-pins"
HANDOFF_BRIEFS_PATH = HOME / ".accounts" / "handoff-briefs"
PANE_SALT_PATH = HOME / ".accounts" / "pane-salt"
NATIVE_REFRESH_LOCK_PATH = HOME / ".accounts" / "native-refresh.lock"
CONFIRM_POLL_LOCK_PATH = HOME / ".accounts" / "confirm-poll.lock"
# Short: a live session is waiting on this request.
CONFIRM_POLL_TIMEOUT_S = 2.5
# The lock file's own mtime is the clock — one file, no extra state to reconcile.
CONFIRM_POLL_COOLDOWN_S = 60.0
CONF_PATH = HOME / ".claude" / "statusline.conf"
MIRROR_LOG = HOME / ".claude" / "accounts-mirror.log"
PROFILE_URL = "https://api.anthropic.com/api/oauth/profile"
USAGE_URL = "https://api.anthropic.com/api/oauth/usage"
TOKEN_URL = "https://platform.claude.com/v1/oauth/token"
OAUTH_CLIENT_ID = "9d1c250a-e61b-44d9-88ed-5944d1962f5e"  # public Claude Code OAuth client (PKCE, no secret)
STALE_AFTER_S = 3 * 3600
SESSION_LIMIT_FALLBACK_S = 5 * 3600
# How long past its reset a window reads as empty with no poll since: two polls of the 120s timer and a miss.
REOPENED_S = 300.0
NATIVE_DAEMON_MIN_VERSION = (2, 1, 220)
NATIVE_REFRESH_WAIT_S = 5.0
NATIVE_REFRESH_POLL_S = 0.1
LEGACY_ROUTE_AGENT_LABEL = "com.claude-accounts-route"
LEGACY_ROUTE_AGENT_PATH = HOME / "Library" / "LaunchAgents" / f"{LEGACY_ROUTE_AGENT_LABEL}.plist"


class AccountsError(RuntimeError):
    pass


class TokenRefreshError(AccountsError):
    """Non-200 from the OAuth token endpoint. `.code` is the HTTP status string
    ("429" = the edge in front of the endpoint is throttling this client)."""

    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(f"token endpoint returned {code}")


def die(msg: str) -> None:
    print(f"accounts: {msg}", file=sys.stderr)
    sys.exit(1)


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def retire_legacy_route_agent() -> None:
    if sys.platform != "darwin":
        return
    try:
        LEGACY_ROUTE_AGENT_PATH.unlink(missing_ok=True)
    except OSError as exc:
        print(f"accounts: could not remove retired route agent plist: {exc}", file=sys.stderr)
    target = f"gui/{os.getuid()}/{LEGACY_ROUTE_AGENT_LABEL}"
    try:
        probe = subprocess.run(
            ["launchctl", "print", target],
            capture_output=True,
            text=True,
            timeout=5,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        print(f"accounts: could not inspect retired route agent: {exc}", file=sys.stderr)
        return
    if probe.returncode != 0:
        return
    try:
        stopped = subprocess.run(
            ["launchctl", "bootout", target],
            capture_output=True,
            text=True,
            timeout=5,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        print(f"accounts: could not stop retired route agent: {exc}", file=sys.stderr)
        return
    if stopped.returncode != 0:
        print("accounts: could not stop retired route agent; will retry", file=sys.stderr)


# ── keychain ──────────────────────────────────────────────────────────────


def kc_read(service: str, account: str | None = None) -> str | None:
    cmd = ["security", "find-generic-password", "-s", service]
    if account is not None:
        cmd += ["-a", account]
    cmd.append("-w")
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if r.returncode != 0:
        return None
    return r.stdout.rstrip("\n")


def kc_delete(service: str) -> bool:
    try:
        r = subprocess.run(
            ["security", "delete-generic-password", "-s", service],
            capture_output=True,
            text=True,
            timeout=5,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return r.returncode == 0


# ── identity ──────────────────────────────────────────────────────────────


def blob_access_token(blob: str) -> str | None:
    try:
        data = json.loads(blob)
    except json.JSONDecodeError:
        return None
    if not isinstance(data, dict):
        return None
    inner = data.get("claudeAiOauth")
    if isinstance(inner, dict) and inner.get("accessToken"):
        return str(inner["accessToken"])
    if data.get("accessToken"):
        return str(data["accessToken"])
    return None


def blob_refresh_expiry(blob: str) -> int | None:
    """Refresh-token expiry (epoch seconds) from the blob, or None.

    The access token expires hourly and self-refreshes; the *refresh* token
    expiring is what actually kills the cred and forces a re-login. Stored so
    the statusline can flag dead accounts without a network call. Value in the
    blob is epoch-ms."""
    try:
        data = json.loads(blob)
    except json.JSONDecodeError:
        return None
    oauth = data.get("claudeAiOauth") if isinstance(data.get("claudeAiOauth"), dict) else data
    raw = oauth.get("refreshTokenExpiresAt") if isinstance(oauth, dict) else None
    try:
        return int(raw) // 1000 if raw is not None else None
    except (TypeError, ValueError):
        return None


def blob_access_expiry(blob: str) -> int | None:
    """Access-token expiry (epoch seconds). A read against /api/oauth/usage
    needs a live access token — an expired one just 401s, so the poller skips
    it rather than trigger a refresh (which would rotate the refresh token)."""
    try:
        data = json.loads(blob)
    except json.JSONDecodeError:
        return None
    oauth = data.get("claudeAiOauth") if isinstance(data.get("claudeAiOauth"), dict) else data
    raw = oauth.get("expiresAt") if isinstance(oauth, dict) else None
    try:
        return int(raw) // 1000 if raw is not None else None
    except (TypeError, ValueError):
        return None


def fetch_profile(access_token: str, timeout: float = 4.0) -> dict | None:
    req = urllib.request.Request(
        PROFILE_URL,
        headers={
            "Accept": "application/json",
            "Content-Type": "application/json",
            "Authorization": f"Bearer {access_token}",
            "anthropic-beta": "oauth-2025-04-20",
            "User-Agent": "claude-code/2.1.34",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode())
    except Exception:
        return None
    return data if isinstance(data, dict) and data.get("account") else None


class PlanCanceled(Exception):
    """The token is valid but its org's plan no longer allows OAuth."""


def fetch_usage(access_token: str, timeout: float = 4.0) -> dict | None:
    """GET /api/oauth/usage as a pure read with the account's access token.
    Returns the parsed usage dict, or None on any failure (401 on an expired
    access token, network error, bad JSON); raises PlanCanceled when the org
    lost OAuth access. Never uses the refresh token, so it can't rotate a
    shared account's credential."""
    req = urllib.request.Request(
        USAGE_URL,
        headers={
            "Accept": "application/json",
            "Content-Type": "application/json",
            "Authorization": f"Bearer {access_token}",
            "anthropic-beta": "oauth-2025-04-20",
            "User-Agent": "claude-code/2.1.34",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode())
    except urllib.error.HTTPError as e:
        if e.code == 403 and _error_code(e) == "oauth_not_allowed_for_organization":
            raise PlanCanceled() from e
        return None
    except Exception:
        return None
    return data if isinstance(data, dict) and "five_hour" in data else None


def _error_code(e: urllib.error.HTTPError) -> str | None:
    try:
        details = json.loads(e.read().decode())["error"]["details"]
        return details.get("error_code")
    except Exception:
        return None


def refresh_blob_access(blob: str, timeout: float = 15.0) -> str | None:
    """Exchange the blob's refresh token for a fresh access token; return the
    updated blob string. The OAuth refresh ROTATES the refresh token, so the
    caller MUST persist the returned blob — dropping it bricks the account (it
    would need a browser /login). Returns None when the blob has no refresh
    token or the response is malformed; raises TokenRefreshError on a non-200
    (429 = the edge fronting the token endpoint is throttling this client).
    Deliberately not called from poll_blobs_usage: polling stays a pure read so
    the statusline can repaint on a timer without rotating anyone's credential."""
    try:
        outer = json.loads(blob)
    except json.JSONDecodeError:
        return None
    oauth = outer.get("claudeAiOauth") if isinstance(outer.get("claudeAiOauth"), dict) else outer
    if not isinstance(oauth, dict) or not oauth.get("refreshToken"):
        return None
    body = json.dumps(
        {
            "grant_type": "refresh_token",
            "refresh_token": oauth["refreshToken"],
            "client_id": OAUTH_CLIENT_ID,
        }
    )
    # curl, not urllib: the edge fronting the token endpoint 429s urllib's client
    # fingerprint but lets a normal one through. The refresh token is piped in on
    # stdin (--data @-), never argv, so it can't surface in the process list.
    proc = subprocess.run(
        [
            "curl", "-sS", "-m", str(int(timeout)),
            "-w", "\n%{http_code}",
            "-X", "POST", TOKEN_URL,
            "-H", "Content-Type: application/json",
            "-H", "Accept: application/json",
            "-H", "User-Agent: claude-cli/2.1.34 (external, cli)",
            "--data", "@-",
        ],
        input=body,
        capture_output=True,
        text=True,
    )
    resp_text, _, code = proc.stdout.rpartition("\n")
    if code.strip() != "200":
        raise TokenRefreshError(code.strip() or f"curl-exit-{proc.returncode}")
    try:
        payload = json.loads(resp_text)
    except json.JSONDecodeError:
        return None
    access, refresh = payload.get("access_token"), payload.get("refresh_token")
    if not (access and refresh):
        return None
    now_ms = int(time.time() * 1000)
    oauth["accessToken"] = access
    oauth["refreshToken"] = refresh
    ttl = payload.get("expires_in")
    if isinstance(ttl, (int, float)):
        oauth["expiresAt"] = now_ms + int(ttl) * 1000
    rt_ttl = payload.get("refresh_token_expires_in")
    if isinstance(rt_ttl, (int, float)):
        oauth["refreshTokenExpiresAt"] = now_ms + int(rt_ttl) * 1000
    else:
        # cc's own rotation omits this field, and blob_expired reads missing as alive.
        oauth.pop("refreshTokenExpiresAt", None)
    if "claudeAiOauth" in outer:
        outer["claudeAiOauth"] = oauth
    else:
        outer = oauth
    return json.dumps(outer)


def usage_to_reset_row(email: str, org_uuid: str, usage: dict, now_ts: int) -> dict:
    """Map an /api/oauth/usage response to an account-resets.json row — the
    exact schema statusline.sh writes for the active account, so a poller-written
    row is indistinguishable from a statusline-written one."""

    def weekly(field: str):
        for lim in usage.get("limits") or []:
            if isinstance(lim, dict) and lim.get("kind") == "weekly_scoped":
                if field == "label":
                    return ((lim.get("scope") or {}).get("model") or {}).get("display_name")
                return lim.get(field)
        return None

    five = usage.get("five_hour") or {}
    seven = usage.get("seven_day") or {}
    scoped_limits = []
    for limit in usage.get("limits") or []:
        if not isinstance(limit, dict):
            continue
        scope = limit.get("scope") or {}
        if not isinstance(scope, dict) or not scope:
            continue
        model = scope.get("model") if isinstance(scope, dict) else {}
        scoped_limits.append(
            {
                "kind": str(limit.get("kind") or ""),
                "label": model.get("display_name") if isinstance(model, dict) else None,
                "used_pct": limit.get("percent"),
                "resets_at": limit.get("resets_at"),
            }
        )
    return {
        "email": email,
        "org_uuid": org_uuid,
        "five_hour_reset": five.get("resets_at"),
        "five_hour_pct": five.get("utilization"),
        "seven_day_reset": seven.get("resets_at"),
        "seven_day_pct": seven.get("utilization"),
        "fable_pct": weekly("percent"),
        "fable_reset": weekly("resets_at"),
        "fable_label": weekly("label"),
        "scoped_limits": scoped_limits,
        "last_seen": now_ts,
    }


def identity_from_profile(profile: dict) -> dict:
    acc = profile.get("account") or {}
    org = profile.get("organization") or {}
    return {
        "uuid": acc.get("uuid"),
        "email": acc.get("email"),
        "org_uuid": org.get("uuid"),
        "org_type": org.get("organization_type"),
        "rate_limit_tier": org.get("rate_limit_tier"),
        "plan": org.get("plan_display_name"),
    }


# ── metadata / config ─────────────────────────────────────────────────────


def _read_conf_var(name: str) -> str | None:
    """None when the conf exists but could not be read."""
    if not CONF_PATH.exists():
        return ""
    try:
        out = subprocess.run(
            ["bash", "-c", f'source "{CONF_PATH}" >/dev/null 2>&1; printf %s "${name}"'],
            capture_output=True,
            text=True,
            timeout=5,
        )
        return out.stdout
    except Exception:
        return None


def _conf_var(name: str) -> str:
    return _read_conf_var(name) or ""


def hard_session_limit_enabled() -> bool:
    """On unless set to 0: route away from accounts at a plan wall."""
    value = os.environ.get("ACCOUNTS_HARD_SESSION_LIMIT") or _conf_var(
        "ACCOUNTS_HARD_SESSION_LIMIT"
    )
    return value != "0"


def handoff_notice_enabled() -> bool:
    """On unless set to 0: a relaunched session is told it was moved, so an
    unattended one can restart the workflows the stopped process took with it."""
    value = os.environ.get("ACCOUNTS_HANDOFF_NOTICE") or _conf_var(
        "ACCOUNTS_HANDOFF_NOTICE"
    )
    return value != "0"


def hold_for_reset_enabled() -> bool:
    """Off unless set to 1: with no account left, wait for a window to reset
    and resume, instead of stopping the session for good."""
    value = os.environ.get("ACCOUNTS_HOLD_FOR_RESET") or _conf_var(
        "ACCOUNTS_HOLD_FOR_RESET"
    )
    return value == "1"


def pins_enabled() -> bool:
    """On unless set to 0: `accounts set <label>` and `accounts pane set` can
    hold routing on one account. Off, AUTO picks by headroom on every launch."""
    return _conf_var("ACCOUNTS_PINS") != "0"


def _pin_writes_allowed() -> bool:
    # An unreadable conf may be one that turns pins off, so nothing writes a pin on it.
    setting = _read_conf_var("ACCOUNTS_PINS")
    return setting is not None and setting != "0"


def _routed_global_mode(pins: bool) -> tuple[dict, int]:
    mode, generation = _load_global_mode_snapshot()
    if not pins and mode["mode"] == "set":
        mode = {**mode, "mode": "auto", "label": None}
    return mode, generation


def _refuse_if_pins_off() -> None:
    setting = _read_conf_var("ACCOUNTS_PINS")
    if setting is None:
        raise AccountsError("could not read statusline.conf to check ACCOUNTS_PINS; try again")
    if setting == "0":
        raise AccountsError(
            "pins are off on this machine (ACCOUNTS_PINS=0); AUTO picks the account with headroom"
        )


def load_label_pairs() -> list[tuple[str, str, str | None]]:
    pairs: list[tuple[str, str, str | None]] = []
    for pair in _conf_var("ACCOUNT_LABELS").split():
        if ":" not in pair:
            continue
        label, pattern = pair.split(":", 1)
        if "|" in pattern:
            email_pat, uuid = pattern.split("|", 1)
            pairs.append((label, email_pat, uuid))
        else:
            pairs.append((label, pattern, None))
    return pairs


def resolve_label(email: str | None, org_uuid: str | None, pairs) -> str:
    if not email:
        return "?"
    bare: str | None = None
    for label, email_pat, uuid in pairs:
        if uuid is not None:
            if fnmatch.fnmatch(email, email_pat) and org_uuid == uuid:
                return label
        elif fnmatch.fnmatch(email, email_pat) and bare is None:
            bare = label
    return bare or email.split("@", 1)[0]


def excluded_labels() -> set[str]:
    raw = os.environ.get("ACCOUNTS_EXCLUDE") or _conf_var("ACCOUNTS_EXCLUDE")
    return set(raw.split())


def route_order() -> list[str]:
    """Label patterns from ACCOUNTS_ROUTE_ORDER, the group routed first leading; empty when unset."""
    raw = _conf_var("ACCOUNTS_ROUTE_ORDER")
    return raw.split()


def route_group(row: dict, order: list[str]) -> int:
    """Index of the first pattern the row's label matches. A label that matches none, or an
    account past the ceilings for receiving work, goes after them all, a last-resort one behind it."""
    if row.get("last_resort"):
        return len(order) + 1
    if not takes_general_work(row):
        return len(order)
    return next(
        (index for index, pattern in enumerate(order) if fnmatch.fnmatchcase(row["label"], pattern)),
        len(order),
    )


def in_route_order(rows: list[dict], order: list[str] | None = None) -> list[dict]:
    """ROWS grouped by the route order, keeping their order within a group."""
    order = route_order() if order is None else order
    return sorted(rows, key=lambda row: route_group(row, order))


def describe_route_order(order: list[str]) -> str:
    if not order:
        return "most room per live session first"
    return f"{' → '.join([*order, 'rest'])}, most room per live session first within each"


def declared_labels(blobs: dict | None = None) -> set[str]:
    if blobs is None:
        blobs = load_blobs()
    conf_labels = {label for label, _, _ in load_label_pairs()}
    return conf_labels | set(blobs.get("accounts") or {})


LEAD_PREFERENCES = ("auto", "codex", "claude")


def lead_preference() -> str:
    """ACCOUNTS_PREFER: the kind of account `accounts lead` puts first; anything else is auto."""
    value = _conf_var("ACCOUNTS_PREFER").strip()
    return value if value in LEAD_PREFERENCES else "auto"


def set_conf_var(name: str, value: str) -> None:
    """Write NAME=VALUE in place of every NAME= line, or append it. Every other byte is kept."""
    try:
        lines = CONF_PATH.read_text().splitlines(keepends=True)
    except FileNotFoundError:
        lines = []
    line = f"{name}={value}\n"
    if any(existing.startswith(f"{name}=") for existing in lines):
        lines = [line if existing.startswith(f"{name}=") else existing for existing in lines]
    else:
        if lines and not lines[-1].endswith("\n"):
            lines[-1] += "\n"
        lines.append(line)
    CONF_PATH.parent.mkdir(parents=True, exist_ok=True)
    CONF_PATH.write_text("".join(lines))


def set_conf_label_token(label: str, token: str | None) -> None:
    """Put TOKEN in place of LABEL's token on the ACCOUNT_LABELS line, or drop
    LABEL's token when TOKEN is None. Every other byte of the file is kept."""
    try:
        lines = CONF_PATH.read_text().splitlines(keepends=True)
    except FileNotFoundError:
        lines = []
    for index, line in enumerate(lines):
        if not line.startswith("ACCOUNT_LABELS="):
            continue
        match = re.match(r'ACCOUNT_LABELS="([^"]*)"', line)
        if not match:
            raise AccountsError(f"ACCOUNT_LABELS in {CONF_PATH} is not a double-quoted list")
        tokens = [t for t in match.group(1).split() if not t.startswith(f"{label}:")]
        if token is not None:
            tokens.append(token)
        lines[index] = f'ACCOUNT_LABELS="{" ".join(tokens)}"' + line[match.end():]
        CONF_PATH.write_text("".join(lines))
        return
    if token is None:
        return
    if lines and not lines[-1].endswith("\n"):
        lines[-1] += "\n"
    lines.append(f'ACCOUNT_LABELS="{token}"\n')
    CONF_PATH.write_text("".join(lines))


# ── headroom ──────────────────────────────────────────────────────────────


def load_resets() -> dict:
    try:
        return json.loads(RESETS_PATH.read_text())
    except Exception:
        return {}


def parse_iso(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        return None


def effective_pcts(row: dict, now: datetime, reopened_s: float = REOPENED_S) -> dict:
    def eff(pct_key: str, reset_key: str) -> float | None:
        pct = row.get(pct_key)
        if pct is None:
            return None
        reset = parse_iso(row.get(reset_key))
        if reset is not None and now >= reset:
            # Past reopened_s only a poll since the reset proves room: a row the poller skips (its
            # access token lapsed) may have been spent again, and stranded switches onto it.
            last_seen = row.get("last_seen")
            polled_since = last_seen is not None and datetime.fromtimestamp(last_seen, tz=timezone.utc) >= reset
            if polled_since or (now - reset).total_seconds() < reopened_s:
                return 0.0
            return float(pct)
        return float(pct)

    return {
        "five_hour": eff("five_hour_pct", "five_hour_reset"),
        "seven_day": eff("seven_day_pct", "seven_day_reset"),
        "fable": eff("fable_pct", "fable_reset"),
    }


def resets_row(resets: dict, email: str | None, org_uuid: str | None) -> dict:
    return resets.get(f"{email}|{org_uuid}", {})


# ── core ops ──────────────────────────────────────────────────────────────


_lock_depth = 0  # accounts is single-threaded; nested locked() must not re-flock


@contextmanager
def locked(blocking: bool = True):
    # A second open()+flock from the same process blocks on macOS.
    # Only the outermost frame flocks.
    global _lock_depth
    if _lock_depth > 0:
        _lock_depth += 1
        try:
            yield
        finally:
            _lock_depth -= 1
        return
    LOCK_PATH.parent.mkdir(parents=True, exist_ok=True)
    handle = open(LOCK_PATH, "w")
    flags = fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB)
    try:
        fcntl.flock(handle, flags)
        _lock_depth = 1
        yield
    finally:
        _lock_depth = 0
        fcntl.flock(handle, fcntl.LOCK_UN)
        handle.close()


def log_line(msg: str, *, echo: bool = True) -> None:
    stamp = now_utc().astimezone().strftime("%Y-%m-%d %H:%M:%S %Z")
    line = f"[{stamp}] {msg}\n"
    if echo:
        sys.stdout.write(line)
        sys.stdout.flush()
    try:
        if MIRROR_LOG.exists() and MIRROR_LOG.stat().st_size > 1_000_000:
            MIRROR_LOG.rename(MIRROR_LOG.with_suffix(".log.1"))
        with open(MIRROR_LOG, "a") as f:
            f.write(line)
    except OSError:
        pass


# ── commands ──────────────────────────────────────────────────────────────


def merge_reset_rows(rows: dict[str, dict]) -> None:
    """Write freshly-polled rows into account-resets.json, preserving every row
    we didn't poll. Re-reads under the accounts lock (serializes accounts writers only —
    the statusline writes this file without the lock). Atomic rename."""
    if not rows:
        return
    with locked():
        current = load_resets()
        current.update(rows)
        RESETS_PATH.parent.mkdir(parents=True, exist_ok=True)
        tmp = RESETS_PATH.with_suffix(".accounts-tmp")
        tmp.write_text(json.dumps(current, indent=1) + "\n")
        os.replace(tmp, RESETS_PATH)


def limit_expires_at(reset: datetime | None, detected_at: float) -> float:
    """When a limit a session was told of at DETECTED_AT ends: its window's reset. One read just after
    the reset may belong to the window that ended, so it holds only for REOPENED_S past the reset."""
    if reset is not None:
        for moment in (reset.timestamp(), reset.timestamp() + REOPENED_S):
            if moment > detected_at:
                return moment
    return detected_at + SESSION_LIMIT_FALLBACK_S


def mark_session_limit(
    email: str,
    org_uuid: str,
    *,
    now_ts: float | None = None,
) -> None:
    with locked():
        key = f"{email}|{org_uuid}"
        detected_at = time.time() if now_ts is None else now_ts
        row = resets_row(load_resets(), email, org_uuid)
        reset = parse_iso(row.get("five_hour_reset"))
        expires_at = limit_expires_at(reset, detected_at)
        limits = load_session_limits(detected_at)
        limits[key] = {
            "detected_at": detected_at,
            "expires_at": expires_at,
        }
        _write_0600(
            SESSION_LIMITS_PATH,
            json.dumps(limits, indent=2, sort_keys=True) + "\n",
        )


def mark_fable_limit(
    email: str,
    org_uuid: str,
    *,
    now_ts: float | None = None,
) -> None:
    with locked():
        key = f"{email}|{org_uuid}|fable"
        detected_at = time.time() if now_ts is None else now_ts
        row = resets_row(load_resets(), email, org_uuid)
        reset = parse_iso(row.get("fable_reset"))
        expires_at = limit_expires_at(reset, detected_at)
        limits = load_session_limits(detected_at)
        limits[key] = {
            "detected_at": detected_at,
            "expires_at": expires_at,
        }
        _write_0600(
            SESSION_LIMITS_PATH,
            json.dumps(limits, indent=2, sort_keys=True) + "\n",
        )


def load_session_limits(now_ts: float) -> dict[str, dict]:
    try:
        limits = json.loads(SESSION_LIMITS_PATH.read_text())
    except (OSError, json.JSONDecodeError):
        return {}
    if not isinstance(limits, dict):
        return {}
    return {
        key: value
        for key, value in limits.items()
        if isinstance(value, dict)
        and float(value.get("expires_at", 0)) > now_ts
    }


def shared_snapshot_enabled() -> bool:
    return _conf_var("SHARED_ACCOUNT_SNAPSHOT") == "1"


def poll_and_write_snapshot(*, collector_locked: bool = False) -> int:
    if not collector_locked:
        with watch_lock():
            return poll_and_write_snapshot(collector_locked=True)
    blobs: dict = {"accounts": {}}
    try:
        with locked():
            blobs = load_blobs()
            sync_profile_credentials(blobs, persist=True)
        refresh_dormant_profiles()
        with locked():
            blobs = load_blobs()
        n = poll_blobs_usage(blobs)
        if shared_snapshot_enabled():
            write_statusline_snapshot(blobs, error=None)
    except Exception as exc:
        if shared_snapshot_enabled():
            try:
                write_statusline_snapshot(blobs, error=type(exc).__name__)
            except Exception:
                pass
        raise
    finally:
        # Other machines' boards ride the same poll: the render path never reaches the network.
        # They come from ssh, not the usage API, so a failed usage read must not leave them stale.
        remote_boards.refresh_all(_conf_var)
        # Each lane's PR states ride it for the same reason.
        lane_ownership.refresh_if_due(time.time())
    return n


def cmd_poll(_args) -> None:
    """Query every stored account's remaining limits and repaint the board."""
    try:
        n = poll_and_write_snapshot()
    except AccountsError as exc:
        if "collector is already running" not in str(exc):
            raise
        print("account collector is already running; poll skipped")
        return
    print(f"refreshed usage for {n} account(s)")


@contextmanager
def watch_lock():
    WATCH_LOCK_PATH.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    handle = open(WATCH_LOCK_PATH, "a+")
    os.chmod(WATCH_LOCK_PATH, 0o600)
    try:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise AccountsError("account collector is already running") from exc
        yield
    finally:
        try:
            fcntl.flock(handle, fcntl.LOCK_UN)
        except OSError:
            pass
        handle.close()


def cmd_watch(args) -> None:
    with watch_lock():
        print(f"watching account usage every {args.interval:g}s; Ctrl-C stops")
        try:
            while True:
                try:
                    n = poll_and_write_snapshot(collector_locked=True)
                    print(f"refreshed usage for {n} account(s)")
                except Exception as exc:  # keep the foreground collector alive
                    error = type(exc).__name__
                    print(f"accounts: watch cycle error: {error}", file=sys.stderr)
                time.sleep(args.interval)
        except KeyboardInterrupt:
            print("accounts watch stopped")


def cmd_refresh(args) -> None:
    """Refresh stale file-backed credentials without a browser."""
    now = time.time()
    with locked():
        blobs = load_blobs()
        sync_profile_credentials(blobs, persist=True)
    accounts = blobs.get("accounts") or {}
    if args.label:
        if args.label not in accounts:
            raise AccountsError(f"no stored blob for '{args.label}'")
        targets = [args.label]
    else:
        targets = []
        for label, e in accounts.items():
            blob = e.get("blob", "")
            acc_exp = blob_access_expiry(blob)
            access_stale = acc_exp is None or now >= acc_exp
            if access_stale and not blob_expired(blob, now):
                targets.append(label)
    if not targets:
        print("nothing to refresh — every access token is current")
        return
    revived = 0
    for label in targets:
        if kc_read(profile_keychain_service(label)):
            print(f"  {label}: active profile credential refreshes inside Claude")
            continue
        try:
            new_blob = refresh_blob_access(accounts[label].get("blob", ""))
        except TokenRefreshError as e:
            if e.code in ("400", "401", "403"):
                print(f"  {label}: HTTP {e.code} — refresh rejected, needs a browser /login")
                _persist_auth_dead(label)
            else:
                hint = (
                    "token endpoint throttled, retry in a minute"
                    if e.code == "429"
                    else "not refreshed"
                )
                print(f"  {label}: HTTP {e.code} — {hint}")
            continue
        except Exception as e:  # noqa: BLE001 - report and move on, never brick a blob
            print(f"  {label}: {type(e).__name__} — not refreshed")
            continue
        if not new_blob:
            print(f"  {label}: no usable refresh token — needs a browser /login")
            _persist_auth_dead(label)
            continue
        # Persist now: the old refresh token is already dead server-side.
        with locked():
            fresh = load_blobs()
            sync_profile_credentials(fresh, persist=False)
            set_entry_blob(fresh.setdefault("accounts", {}).setdefault(label, {}), new_blob)
            write_profile_credentials(label, new_blob)
            save_blobs(fresh)
        revived += 1
        print(f"  {label}: refreshed")
    if revived:
        poll_blobs_usage(load_blobs())
        print(f"repainted board for {revived} refreshed account(s)")


# ── token vault + native profile router ───────────────────────────────────
# Long-lived per-account tokens minted by `claude setup-token`, stored in a
# 0600 file OUTSIDE ~/.claude (the nightly archival chain mirrors ~/.claude
# session data to a remote host in plaintext — long-lived tokens must never land in an
# archived path). These tokens are for headless jobs, not interactive routing.

TOKEN_VAULT_PATH = HOME / ".accounts" / "vault.json"
TOKEN_LIFETIME_S = 364 * 24 * 3600
TOKEN_RE = re.compile(r"sk-ant-[A-Za-z0-9_-]{20,}")
PROFILES_PATH = HOME / ".accounts" / "profiles"
LEASES_PATH = HOME / ".accounts" / "leases.json"
CLAUDE_HOME = HOME / ".claude"
CLAUDE_STATE_PATH = HOME / ".claude.json"
LEASE_STALE_S = 30.0
FORGET_DRAIN_S = 60.0

PROFILE_SHARED_ENTRIES = (
    "CLAUDE.md",
    "agents",
    "certificate",
    "commands",
    "file-history",
    "history.jsonl",
    "hooks",
    "ide",
    "jobs",
    "parallel-agents.md",
    "paste-cache",
    "plans",
    "plugins",
    "pr-conventions.md",
    "projects",
    "remote-settings.json",
    "session-env",
    "session-history.jsonl",
    "sessions",
    "settings.json",
    "settings.local.json",
    "shell-snapshots",
    "skills",
    "slash-commands.json",
    "statusline.conf",
    "statusline.sh",
    "tasks",
    "workflows",
)

PROFILE_ACCOUNT_STATE_KEYS = {
    "additionalModelCostsCache",
    "additionalModelOptionsCache",
    "cachedDynamicConfigs",
    "cachedExperimentData",
    "cachedExperimentFeatures",
    "cachedExtraUsageDisabledReason",
    "cachedGrowthBookFeatures",
    "cachedGrowthBookFeaturesAt",
    "cachedStatsigGates",
    "clientDataCacheSlots",
    "fableOverageConsentV2",
    "modelAccessCache",
    "oauthAccount",
    "orgModelDefaultCache",
    "overageCreditGrantCache",
    "passesEligibilityCache",
    "penguinModeOrgEnabled",
    "s1mAccessCache",
    "userID",
}

# Default-profile credential source used to capture login and refresh state.
CRED_FILE = HOME / ".claude" / ".credentials.json"
MODE_PATH = HOME / ".accounts" / "mode.json"
BOARD_SCHEDULE_PATH = HOME / ".accounts" / "board-schedule.json"
BLOBS_PATH = HOME / ".accounts" / "blobs.json"


def native_profile_path(label: str) -> Path:
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", label):
        raise AccountsError(f"invalid account label: {label!r}")
    return PROFILES_PATH / label


def _seed_profile_state(profile: Path) -> None:
    state_path = profile / ".claude.json"
    if state_path.exists():
        return
    try:
        state = json.loads(CLAUDE_STATE_PATH.read_text())
    except (OSError, json.JSONDecodeError):
        state = {"hasCompletedOnboarding": True}
    for key in PROFILE_ACCOUNT_STATE_KEYS:
        state.pop(key, None)
    _write_0600(state_path, json.dumps(state, indent=2, sort_keys=True) + "\n")


def clear_profile_account_state(label: str) -> None:
    state_path = native_profile_path(label) / ".claude.json"
    try:
        state = json.loads(state_path.read_text())
    except (OSError, json.JSONDecodeError):
        state = {"hasCompletedOnboarding": True}
    if not isinstance(state, dict):
        state = {"hasCompletedOnboarding": True}
    for key in PROFILE_ACCOUNT_STATE_KEYS:
        state.pop(key, None)
    _write_0600(state_path, json.dumps(state, indent=2, sort_keys=True) + "\n")


def _make_profile_dir(label: str) -> Path:
    profile = native_profile_path(label)
    profile.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(PROFILES_PATH, 0o700)
    os.chmod(profile, 0o700)
    return profile


def _share_profile_entries(profile: Path) -> None:
    _seed_profile_state(profile)
    for name in PROFILE_SHARED_ENTRIES:
        source = CLAUDE_HOME / name
        target = profile / name
        if not source.exists():
            continue
        if target.is_symlink():
            if target.resolve(strict=False) == source.resolve(strict=False):
                continue
            target.unlink()
        elif target.exists():
            continue
        target.symlink_to(source, target_is_directory=source.is_dir())


def prepare_login_profile(label: str) -> Path:
    profile = _make_profile_dir(label)
    _share_profile_entries(profile)
    return profile


def ensure_native_profile(label: str, entry: dict) -> Path:
    profile = _make_profile_dir(label)

    stored_blob = entry.get("blob", "")
    if not blob_access_token(stored_blob):
        raise AccountsError(f"'{label}' has no usable OAuth credential")
    credentials = profile / ".credentials.json"
    try:
        profile_blob = credentials.read_text()
    except OSError:
        profile_blob = ""
    if not blob_access_token(profile_blob):
        _write_0600(credentials, stored_blob)
    else:
        os.chmod(credentials, 0o600)

    _share_profile_entries(profile)
    return profile


def _mcp_oauth(text: str) -> dict | None:
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        return None
    if not isinstance(data, dict):
        return None
    mcp_oauth = data.get("mcpOAuth")
    if not isinstance(mcp_oauth, dict) or not mcp_oauth:
        return None
    return mcp_oauth


def _write_profile_credentials_file(credentials: Path, blob: str) -> None:
    # cc keeps the profile's MCP logins beside claudeAiOauth; a router blob must not erase them.
    try:
        kept = _mcp_oauth(credentials.read_text())
    except OSError:
        kept = None
    if kept:
        try:
            data = json.loads(blob)
        except json.JSONDecodeError:
            data = None
        if isinstance(data, dict):
            blob = json.dumps({**data, "mcpOAuth": kept})
    _write_0600(credentials, blob)


def write_profile_credentials(label: str, blob: str) -> None:
    profile = native_profile_path(label)
    if profile.exists():
        _write_profile_credentials_file(profile / ".credentials.json", blob)


def reset_profile_keychain(label: str) -> bool:
    """Delete the profile's keychain item so cc falls back to .credentials.json.
    cc reads the item or the file whole, so the item's MCP logins move to the file first."""
    service = profile_keychain_service(label)
    item = kc_read(service)
    if not item:
        return True
    mcp_oauth = _mcp_oauth(item)
    if mcp_oauth:
        credentials = native_profile_path(label) / ".credentials.json"
        try:
            current = json.loads(credentials.read_text())
        except (OSError, json.JSONDecodeError):
            current = {}
        if not isinstance(current, dict):
            current = {}
        _write_0600(credentials, json.dumps({**current, "mcpOAuth": mcp_oauth}))
    if not kc_delete(service):
        return False
    carried = "carried" if mcp_oauth else "none to carry"
    log_line(f"{label}: reset profile keychain item; MCP logins {carried}", echo=False)
    return True


def _token_matches_entry_identity(token: str | None, entry: dict) -> bool:
    profile = fetch_profile(token) if token else None
    if not profile:
        return False
    identity = identity_from_profile(profile)
    return (
        identity["email"] == entry.get("email")
        and identity["org_uuid"] == entry.get("org_uuid")
    )


def _pin_known_profile_login(
    source_label: str,
    identity: dict,
    login_blob: str,
    blobs: dict,
) -> tuple[str | None, bool]:
    mode = load_mode()
    target_label = resolve_label(
        identity.get("email"),
        identity.get("org_uuid"),
        load_label_pairs(),
    )
    target = (blobs.get("accounts") or {}).get(target_label)
    if target_label == source_label or not target:
        return None, False
    transferred = False
    if entry_needs_login(target, time.time()):
        if not reset_profile_keychain(target_label):
            return None, False
        clear_profile_account_state(target_label)
        set_entry_blob(target, login_blob)
        target["email"] = identity["email"] or target.get("email")
        target["org_uuid"] = identity["org_uuid"] or target.get("org_uuid")
        target["org_type"] = identity["org_type"] or target.get("org_type")
        target["plan"] = identity.get("plan") or target.get("plan")
        write_profile_credentials(target_label, login_blob)
        transferred = True
    if not _pin_writes_allowed():
        return target_label, transferred
    if mode.get("policy_scope") == "pane":
        if mode.get("label") == source_label:
            _save_pane_pin(target_label)
    else:
        save_mode("set", target_label)
    return target_label, transferred


def sync_profile_credentials(blobs: dict, *, persist: bool) -> set[str]:
    changed = False
    persist_login = False
    blocked_labels: set[str] = set()
    for label, entry in (blobs.get("accounts") or {}).items():
        credentials = native_profile_path(label) / ".credentials.json"
        profile_blob = profile_live_blob(label)
        if profile_blob is None:
            continue
        stored_blob = entry.get("blob", "")
        access_token = blob_access_token(profile_blob)
        if not access_token:
            if not blob_access_token(stored_blob):
                blocked_labels.add(label)
                mark_auth_dead(label, entry, time.time())
                changed = True
                continue
            if not reset_profile_keychain(label):
                blocked_labels.add(label)
                mark_auth_dead(label, entry, time.time())
                changed = True
                continue
            _write_profile_credentials_file(credentials, stored_blob)
            clear_profile_account_state(label)
            set_entry_blob(entry, stored_blob)
            changed = True
            print(
                f"warning: repaired {label} unusable profile credential",
                file=sys.stderr,
            )
            continue
        if profile_blob == stored_blob:
            continue
        profile = fetch_profile(access_token)
        if not profile:
            # An expired candidate can't prove identity — that is staleness,
            # not a hijack. Leave the stored blob and keep the row routable;
            # verify-at-pick refreshes the live lineage when it's chosen.
            if blob_access_expiry(profile_blob) is not None and blob_access_expiry(
                profile_blob
            ) <= time.time():
                continue
            blocked_labels.add(label)
            continue
        identity = identity_from_profile(profile)
        expected_email = entry.get("email")
        expected_org_uuid = entry.get("org_uuid")
        if not expected_email or not expected_org_uuid:
            stored_access_token = blob_access_token(stored_blob)
            stored_profile = fetch_profile(stored_access_token) if stored_access_token else None
            if not stored_profile:
                blocked_labels.add(label)
                continue
            stored_identity = identity_from_profile(stored_profile)
            expected_email = expected_email or stored_identity["email"]
            expected_org_uuid = expected_org_uuid or stored_identity["org_uuid"]
        email_mismatch = identity["email"] != expected_email
        org_mismatch = identity["org_uuid"] != expected_org_uuid
        if email_mismatch or org_mismatch:
            if not blob_access_token(stored_blob):
                blocked_labels.add(label)
                mark_auth_dead(label, entry, time.time())
                print(
                    f"warning: {label} profile login does not match its stored identity; "
                    "blocked routing",
                    file=sys.stderr,
                )
                changed = True
                continue
            if not reset_profile_keychain(label):
                blocked_labels.add(label)
                mark_auth_dead(label, entry, time.time())
                print(
                    f"warning: {label} profile login does not match its stored identity; "
                    "could not remove the mismatched profile credential",
                    file=sys.stderr,
                )
                changed = True
                continue
            _write_profile_credentials_file(credentials, stored_blob)
            clear_profile_account_state(label)
            set_entry_blob(entry, stored_blob)
            entry["email"] = expected_email
            entry["org_uuid"] = expected_org_uuid
            pinned_label, transferred = _pin_known_profile_login(
                label,
                identity,
                profile_blob,
                blobs,
            )
            if pinned_label:
                blocked_labels.discard(pinned_label)
            persist_login = persist_login or transferred
            changed = True
            print(
                f"warning: repaired {label} profile login from its stored identity",
                file=sys.stderr,
            )
            continue
        set_entry_blob(entry, profile_blob)
        entry["email"] = identity["email"] or entry.get("email")
        entry["org_uuid"] = identity["org_uuid"] or entry.get("org_uuid")
        entry["org_type"] = identity["org_type"] or entry.get("org_type")
        entry["plan"] = identity.get("plan") or entry.get("plan")
        changed = True
    if changed and (persist or persist_login):
        save_blobs(blobs)
    return blocked_labels


def _load_global_mode_snapshot() -> tuple[dict, int]:
    default = {"mode": "auto", "label": None, "global_generation": 0}
    try:
        with MODE_PATH.open() as mode_file:
            try:
                mode = json.load(mode_file)
            except json.JSONDecodeError:
                mode = default
    except OSError:
        return default, 0
    if not isinstance(mode, dict) or mode.get("mode") not in ("auto", "set", "fable"):
        return default, 0
    generation = mode.get("global_generation", 0)
    if not isinstance(generation, int) or isinstance(generation, bool) or generation < 0:
        generation = 0
    return {
        "mode": mode["mode"],
        "label": mode.get("label"),
        "global_generation": generation,
    }, generation


_AUTO_IDENTITY = object()


def _boot_identity() -> str | None:
    linux_boot_id = Path("/proc/sys/kernel/random/boot_id")
    try:
        value = linux_boot_id.read_text().strip()
        if value:
            return value
    except OSError:
        pass
    try:
        result = subprocess.run(
            ["sysctl", "-n", "kern.boottime"],
            capture_output=True,
            text=True,
            timeout=2,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    value = result.stdout.strip()
    return value or None


def _controlling_tty() -> str | None:
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        try:
            if stream.isatty():
                return os.ttyname(stream.fileno())
        except (AttributeError, OSError):
            continue
    return None


def pane_identity_material(
    *,
    env: dict[str, str] | None = None,
    tty_path: str | None | object = _AUTO_IDENTITY,
    boot_id: str | None | object = _AUTO_IDENTITY,
) -> bytes:
    values = os.environ if env is None else env
    tmux = values.get("TMUX")
    tmux_pane = values.get("TMUX_PANE")
    if tmux and tmux_pane:
        server = tmux.split(",", 1)[0]
        if server:
            return f"tmux:{server}\0{tmux_pane}".encode()
    iterm = values.get("ITERM_SESSION_ID")
    if iterm:
        return f"iterm:{iterm}".encode()
    term_session = values.get("TERM_SESSION_ID")
    if term_session:
        return f"term:{term_session}".encode()
    term_program = values.get("TERM_PROGRAM", "").lower()
    wezterm = values.get("WEZTERM_PANE")
    if wezterm and term_program == "wezterm":
        return f"wezterm:{wezterm}".encode()
    kitty = values.get("KITTY_WINDOW_ID")
    if kitty and (term_program == "kitty" or values.get("TERM") == "xterm-kitty"):
        return f"kitty:{kitty}".encode()
    tty_value = _controlling_tty() if tty_path is _AUTO_IDENTITY else tty_path
    boot_value = _boot_identity() if boot_id is _AUTO_IDENTITY else boot_id
    if tty_value and boot_value:
        return f"tty:{boot_value}\0{tty_value}".encode()
    raise AccountsError("cannot identify this terminal pane unambiguously")


def _read_pane_salt() -> bytes | None:
    try:
        encoded = PANE_SALT_PATH.read_text().strip()
        salt = bytes.fromhex(encoded)
        if len(salt) != 32:
            raise ValueError
        os.chmod(PANE_SALT_PATH, 0o600)
        return salt
    except (OSError, ValueError):
        return None


def _pane_salt() -> bytes:
    salt = _read_pane_salt()
    if salt is not None:
        return salt
    with locked():
        salt = _read_pane_salt()
        if salt is not None:
            return salt
        salt = os.urandom(32)
        _write_0600(PANE_SALT_PATH, salt.hex() + "\n")
        return salt


def pane_key(*, env: dict[str, str] | None = None) -> str:
    return hmac.new(_pane_salt(), pane_identity_material(env=env), hashlib.sha256).hexdigest()


def _pane_pin_path() -> Path:
    return PANE_PINS_PATH / f"{pane_key()}.json"


def _load_pane_pin(global_generation: int) -> tuple[dict | None, tuple[int, int] | None]:
    try:
        path = _pane_pin_path()
    except AccountsError:
        return None, None
    try:
        with path.open() as pin_file:
            stat = os.fstat(pin_file.fileno())
            pin = json.load(pin_file)
    except (OSError, json.JSONDecodeError):
        return None, None
    file_generation = (stat.st_ino, stat.st_mtime_ns)
    if (
        not isinstance(pin, dict)
        or pin.get("version") != 1
        or not isinstance(pin.get("label"), str)
        or pin.get("base_global_generation") != global_generation
    ):
        return None, file_generation
    return pin, file_generation


def _mode_store_is_v2() -> bool:
    try:
        record = json.loads(MODE_PATH.read_text())
    except (OSError, json.JSONDecodeError):
        return False
    generation = record.get("global_generation") if isinstance(record, dict) else None
    return bool(
        isinstance(record, dict)
        and record.get("version") == 2
        and isinstance(generation, int)
        and not isinstance(generation, bool)
        and generation >= 0
        and record.get("mode") in ("auto", "set", "fable")
    )


def _migrate_mode_store() -> None:
    if _mode_store_is_v2():
        return
    with locked():
        if _mode_store_is_v2():
            return
        mode, generation = _load_global_mode_snapshot()
        _write_0600(
            MODE_PATH,
            json.dumps(
                {
                    "version": 2,
                    "mode": mode["mode"],
                    "label": mode.get("label"),
                    "global_generation": generation,
                },
                sort_keys=True,
            )
            + "\n",
        )


def load_mode_snapshot() -> tuple[dict, tuple[int, tuple[int, int] | None]]:
    _migrate_mode_store()
    pins = pins_enabled()
    global_mode, global_generation = _routed_global_mode(pins)
    if not pins:
        return {**global_mode, "policy_scope": "global"}, (global_generation, None)
    pin, pane_generation = _load_pane_pin(global_generation)
    if pin is not None:
        return {
            "mode": "set",
            "label": pin["label"],
            "global_generation": global_generation,
            "policy_scope": "pane",
        }, (global_generation, pane_generation)
    return {
        **global_mode,
        "policy_scope": "global",
    }, (global_generation, pane_generation)


def load_mode() -> dict:
    mode = load_mode_snapshot()[0]
    result = {"mode": mode["mode"], "label": mode.get("label")}
    if mode.get("policy_scope") == "pane":
        result["policy_scope"] = "pane"
    return result


def save_mode(mode: str, label: str | None) -> None:
    if mode not in ("auto", "set", "fable"):
        raise AccountsError(f"invalid routing mode: {mode}")
    with locked():
        _, generation = _load_global_mode_snapshot()
        record = {
            "version": 2,
            "mode": mode,
            "label": label,
            "global_generation": generation + 1,
        }
        _write_0600(MODE_PATH, json.dumps(record, sort_keys=True) + "\n")
        if PANE_PINS_PATH.exists():
            for pin_path in PANE_PINS_PATH.glob("*.json"):
                pin_path.unlink(missing_ok=True)


def save_pane_pin(label: str) -> None:
    if label not in declared_labels():
        raise AccountsError(f"'{label}' is not a declared account label")

    _save_pane_pin(label)


def _save_pane_pin(label: str) -> None:
    _migrate_mode_store()
    with locked():
        _, global_generation = _load_global_mode_snapshot()
        path = _pane_pin_path()
        PANE_PINS_PATH.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(PANE_PINS_PATH, 0o700)
        _write_0600(
            path,
            json.dumps(
                {
                    "version": 1,
                    "label": label,
                    "base_global_generation": global_generation,
                },
                sort_keys=True,
            )
            + "\n",
        )


def clear_pane_pin() -> None:
    with locked():
        _pane_pin_path().unlink(missing_ok=True)


def _write_0600(path: Path, text: str) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    tmp = Path(tmp_name)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(text)
        os.replace(tmp, path)
    except Exception:
        try:
            os.close(fd)
        except OSError:
            pass
        tmp.unlink(missing_ok=True)
        raise


def _preserve_corrupt(path: Path) -> None:
    """Copy an unparseable store aside so a bad read can't silently destroy it."""
    try:
        content = path.read_bytes()
        newest = max(path.parent.glob(f"{path.name}.corrupt.*"), default=None)
        if newest is not None and newest.read_bytes() == content:
            return  # already preserved; don't pile up one copy per daemon pass
        backup = path.with_name(f"{path.name}.corrupt.{int(time.time())}")
        n = 0
        while backup.exists():  # same-second different corruption: never clobber a backup
            n += 1
            backup = path.with_name(f"{path.name}.corrupt.{int(time.time())}.{n}")
        shutil.copy2(path, backup)
        log_line(f"warn: unreadable {path.name} preserved as {backup.name}")
    except OSError:
        pass


def load_blobs() -> dict:
    try:
        raw = BLOBS_PATH.read_text()
    except FileNotFoundError:
        return {"version": 1, "accounts": {}}
    except OSError as exc:
        # Present but unreadable (perms, I/O): treating it as empty would let the
        # next capture overwrite the store with one account. Refuse instead.
        raise AccountsError(f"{BLOBS_PATH} unreadable ({exc}) — refusing to treat as empty") from exc
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        _preserve_corrupt(BLOBS_PATH)
        raise AccountsError(f"{BLOBS_PATH} is corrupt — refusing to treat as empty")
    if not isinstance(parsed, dict):
        _preserve_corrupt(BLOBS_PATH)
        raise AccountsError(f"{BLOBS_PATH} is invalid — refusing to treat as empty")
    return parsed


def save_blobs(blobs: dict) -> None:
    _write_0600(BLOBS_PATH, json.dumps(blobs, indent=2, sort_keys=True) + "\n")


def live_cred() -> tuple[str | None, str | None]:
    """The credential cc is actually using, mirroring cc's own read order
    (its store is literally 'keychain-with-plaintext-fallback', re-read on a
    ~30s TTL): the keychain slot when it exists, else .credentials.json.
    Returns (blob, 'keychain'|'file') or (None, None)."""
    kc = kc_read(LIVE_SERVICE)
    if kc:
        return kc, "keychain"
    try:
        return CRED_FILE.read_text(), "file"
    except OSError:
        return None, None


def capture_live_to_blobs(blobs: dict) -> str | None:
    """Fold cc's current credential back into the store so the account stays
    pollable and its next restore is current. cc refreshes into the KEYCHAIN
    (recreating the slot and deleting the file), so the live source oscillates
    keychain<->file. Returns the active label if identified."""
    live, _src = live_cred()
    if live is None:
        return None
    tok = blob_access_token(live)
    if not tok:
        return None
    for label, e in (blobs.get("accounts") or {}).items():
        if blob_access_token(e.get("blob", "")) == tok:
            # cc is actively holding this credential — proof of life beats any
            # earlier rejected-refresh stamp (a lagged stored blob can 400 on
            # a refresh token cc has already rotated past).
            if e.get("auth_dead_at"):
                e.pop("auth_dead_at", None)
                save_blobs(blobs)
            return label  # unchanged
    # token changed (cc refreshed) — attribute via profile and update its entry
    prof = fetch_profile(tok)
    if not prof:
        return None
    ident = identity_from_profile(prof)
    label = resolve_label(ident.get("email"), ident.get("org_uuid"), load_label_pairs())
    acct = blobs.setdefault("accounts", {}).setdefault(label, {})
    set_entry_blob(acct, live)
    acct.update({"email": ident.get("email"), "org_uuid": ident.get("org_uuid")})
    save_blobs(blobs)
    return label


def blob_expired(blob: str, now_ts: float) -> bool:
    """True when the stored credential can no longer be used to switch — no
    refresh token at all, or a known refresh expiry in the past. cc's rotation
    rewrites carry refreshToken but OMIT refreshTokenExpiresAt (only fresh
    /login blobs have it), so a missing expiry is alive, not dead. This is the
    'needs a fresh /login' state the statusline flags ⚠login."""
    try:
        data = json.loads(blob)
    except json.JSONDecodeError:
        return True
    oauth = data.get("claudeAiOauth") if isinstance(data.get("claudeAiOauth"), dict) else data
    if not isinstance(oauth, dict) or not oauth.get("refreshToken"):
        return True
    exp = blob_refresh_expiry(blob)
    return exp is not None and now_ts >= exp


def entry_needs_login(entry: dict, now_ts: float) -> bool:
    """Routing/board verdict for one stored account: the blob's own metadata
    says it is unusable, or a live refresh attempt was rejected server-side
    (`auth_dead_at` — metadata can look alive while the server says no)."""
    return bool(entry.get("auth_dead_at")) or blob_expired(entry.get("blob", ""), now_ts)


def set_entry_blob(entry: dict, blob: str) -> None:
    """Every blob write comes through here so a fresh credential — a /login,
    a profile sync, a successful refresh — always clears the rejected flag."""
    entry["blob"] = blob
    entry.pop("auth_dead_at", None)


def mark_auth_dead(label: str, entry: dict, now_ts: float) -> None:
    """Record a server-rejected refresh."""
    entry["auth_dead_at"] = int(now_ts)


def _persist_plan_canceled(label: str, canceled: bool) -> None:
    with locked():
        fresh = load_blobs()
        entry = (fresh.get("accounts") or {}).get(label)
        if entry is None:
            return
        if canceled:
            entry["plan_canceled_at"] = entry.get("plan_canceled_at") or int(time.time())
        else:
            entry.pop("plan_canceled_at", None)
        save_blobs(fresh)


def _persist_auth_dead(label: str) -> None:
    """Stamp + save outside any existing lock (cmd_refresh's failure paths)."""
    with locked():
        fresh = load_blobs()
        entry = (fresh.get("accounts") or {}).get(label)
        if entry is not None:
            mark_auth_dead(label, entry, time.time())
            save_blobs(fresh)


def verify_entry_auth(label: str, entry: dict, now_ts: float) -> str:
    """'ok' | 'ok_rotated' | 'dead' | 'unavailable'. Exercises the refresh only
    when the access token is already expired — the one moment metadata can lie
    (a rotated blob carries a refreshToken the server may still reject). poll
    never does this; a session launch is rare enough to spend a rotation on.

    A profile-scoped keychain item is cc's own lineage and is cc-write-only
    here (rotating it from outside would strand the item above any fresher
    file in cc's read order). Item present → route and let cc prove it at
    launch, where a failure is visible immediately rather than mid-session."""
    item = kc_read(profile_keychain_service(label))
    if item:
        if blob_expired(item, now_ts):
            # cc will keep choosing this item by existence, not validity —
            # a lapsed refresh there is a real needs-/login, today.
            mark_auth_dead(label, entry, now_ts)
            return "dead"
        return "ok"
    blob = entry.get("blob", "")
    exp = blob_access_expiry(blob)
    if exp is not None and now_ts < exp:
        return "ok"
    try:
        new_blob = refresh_blob_access(blob)
    except TokenRefreshError as e:
        if e.code in ("400", "401", "403"):
            mark_auth_dead(label, entry, now_ts)
            return "dead"
        # Throttled or server-side trouble is not proof of death — just not now.
        return "unavailable"
    except Exception:
        return "unavailable"
    if not new_blob:
        mark_auth_dead(label, entry, now_ts)
        return "dead"
    set_entry_blob(entry, new_blob)
    write_profile_credentials(label, new_blob)
    return "ok_rotated"


def profile_keychain_service(label: str) -> str:
    """cc scopes its keychain item per config dir: the service name carries the
    first 8 hex of sha256 over the CLAUDE_CONFIG_DIR path."""
    digest = hashlib.sha256(str(native_profile_path(label)).encode()).hexdigest()[:8]
    return f"{LIVE_SERVICE}-{digest}"


def profile_live_blob(label: str) -> str | None:
    """The credential cc is actually using for this profile, mirroring cc's
    read order: the profile-scoped keychain item when it exists, else the
    profile's .credentials.json. The file is a one-shot seed — cc's first
    rotation moves the lineage into the keychain item, so the item is truth."""
    kc = kc_read(profile_keychain_service(label))
    if kc:
        return kc
    try:
        return (native_profile_path(label) / ".credentials.json").read_text()
    except OSError:
        return None


def _usable_native_claude(path: Path) -> bool:
    # ~/.local/bin/claude is the router's wrapper once installed; run as Claude, it would loop back into the router.
    try:
        resolved = path.resolve(strict=True)
        if not os.access(resolved, os.X_OK):
            return False
        with resolved.open("rb") as handle:
            head = handle.read(4096)
    except OSError:
        return False
    return not (head.startswith(b"#!") and b"claude-router" in head)


def native_claude_binary() -> str | None:
    explicit = os.environ.get("CLAUDE_REAL_BIN")
    if explicit and _usable_native_claude(Path(explicit)):
        return explicit
    native = HOME / ".local/bin/claude"
    if _usable_native_claude(native):
        # The file that was checked, not the link: an install puts the router's wrapper at this path.
        return str(native.resolve())
    versions = HOME / ".local/share/claude/versions"
    try:
        newest = max(
            (path for path in versions.iterdir() if _usable_native_claude(path)),
            key=lambda path: path.stat().st_mtime,
            default=None,
        )
    except OSError:
        newest = None
    if newest is not None:
        return str(newest)
    binary = shutil.which("claude")
    if binary and _usable_native_claude(Path(binary)):
        return binary
    return None


def native_profile_refresh_supported(binary: str) -> bool:
    try:
        version = subprocess.run(
            [binary, "--version"],
            capture_output=True,
            text=True,
            timeout=3,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    match = re.search(r"\b(\d+)\.(\d+)\.(\d+)\b", version.stdout)
    if (
        version.returncode != 0
        or match is None
        or tuple(map(int, match.groups())) < NATIVE_DAEMON_MIN_VERSION
    ):
        return False
    try:
        help_result = subprocess.run(
            [binary, "daemon", "run", "--help"],
            capture_output=True,
            text=True,
            timeout=3,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    help_text = help_result.stdout + help_result.stderr
    required = ("run [json-path]", "--json-path", "--log-file")
    return help_result.returncode == 0 and all(
        marker in help_text for marker in required
    )


@contextmanager
def try_native_refresh_lock():
    NATIVE_REFRESH_LOCK_PATH.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        handle = open(NATIVE_REFRESH_LOCK_PATH, "w")
    except OSError:
        yield None
        return
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        handle.close()
        yield None
        return
    try:
        yield handle
    finally:
        # Native daemons inherit this descriptor, so the lock outlives this process.
        handle.close()


def refresh_keychain_profiles(
    labels: list[str],
    now_ts: float | None = None,
    *,
    wait_s: float = NATIVE_REFRESH_WAIT_S,
) -> int:
    if not labels:
        return 0
    with try_native_refresh_lock() as refresh_lock:
        if refresh_lock is None:
            return 0
        binary = native_claude_binary()
        if binary is None or not native_profile_refresh_supported(binary):
            return 0
        now_ts = time.time() if now_ts is None else now_ts
        before = {
            label: profile_live_blob(label) or ""
            for label in labels
        }
        processes: list[subprocess.Popen] = []
        json_paths: list[Path] = []
        launched: set[str] = set()
        for index, label in enumerate(labels):
            fd, json_name = tempfile.mkstemp(
                prefix=f"claude-auth-refresh-{os.getpid()}-{index}-",
                suffix=".json",
            )
            os.close(fd)
            json_path = Path(json_name)
            json_path.unlink()
            json_paths.append(json_path)
            env = os.environ.copy()
            for name in (
                "ANTHROPIC_API_KEY",
                "ANTHROPIC_AUTH_TOKEN",
                "CLAUDE_CODE_OAUTH_TOKEN",
            ):
                env.pop(name, None)
            env["CLAUDE_CONFIG_DIR"] = str(native_profile_path(label))
            try:
                process = subprocess.Popen(
                    [
                        binary,
                        "daemon",
                        "run",
                        "--origin",
                        "transient",
                        "--json-path",
                        str(json_path),
                        "--log-file",
                        os.devnull,
                    ],
                    env=env,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    start_new_session=True,
                    pass_fds=(refresh_lock.fileno(),),
                )
            except OSError:
                continue
            processes.append(process)
            launched.add(label)

        refreshed: set[str] = set()
        deadline = time.monotonic() + wait_s
        try:
            while launched - refreshed:
                for label in launched - refreshed:
                    blob = profile_live_blob(label) or ""
                    expiry = blob_access_expiry(blob)
                    if blob_access_token(blob) and (
                        blob != before[label]
                        or (expiry is not None and expiry > now_ts)
                    ):
                        refreshed.add(label)
                if not launched - refreshed or time.monotonic() >= deadline:
                    break
                time.sleep(NATIVE_REFRESH_POLL_S)
            return len(refreshed)
        finally:
            for process in processes:
                if process.poll() is not None:
                    continue
                process.terminate()
                try:
                    process.wait(timeout=1.0)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=1.0)
            for json_path in json_paths:
                json_path.unlink(missing_ok=True)


def refresh_dormant_profiles(labels: set[str] | None = None) -> int:
    now = time.time()
    refreshed = 0
    changed = False
    keychain_labels: list[str] = []
    with locked():
        blobs = load_blobs()
        active_labels = {
            lease.get("label") for lease in load_session_leases()
        }
        excluded = excluded_labels()
        for label, entry in (blobs.get("accounts") or {}).items():
            if labels is not None and label not in labels:
                continue
            if label in active_labels or label in excluded:
                continue
            blob = profile_live_blob(label) or entry.get("blob", "")
            access_expiry = blob_access_expiry(blob)
            if access_expiry is not None and access_expiry > now:
                continue
            if blob_expired(blob, now):
                continue
            keychain_service = profile_keychain_service(label)
            keychain_blob = kc_read(keychain_service)
            if keychain_blob:
                keychain_labels.append(label)
                continue
            try:
                new_blob = refresh_blob_access(blob)
            except TokenRefreshError as exc:
                if exc.code in ("400", "401", "403"):
                    mark_auth_dead(label, entry, now)
                    changed = True
                continue
            except Exception:
                continue
            if not new_blob:
                continue
            if not _token_matches_entry_identity(blob_access_token(new_blob), entry):
                continue
            set_entry_blob(entry, new_blob)
            write_profile_credentials(label, new_blob)
            refreshed += 1
            changed = True
        if changed:
            save_blobs(blobs)
    return refreshed + refresh_keychain_profiles(keychain_labels, now)


def poll_blobs_usage(blobs: dict) -> int:
    """Query each stored account's remaining limits with its OWN access token
    and write them to the board (account-resets.json). Pure reads. Skips blobs
    whose access token has expired (would 401) — those show the reset-aware
    estimate until the account is next active and its blob refreshes. One dead
    account only ages its own row; the poll fails only when nothing answered."""
    now = int(time.time())
    fresh: dict[str, dict] = {}
    failed = 0
    for label, e in (blobs.get("accounts") or {}).items():
        stored_blob = e.get("blob", "")
        blob = profile_live_blob(label) or stored_blob
        exp = blob_access_expiry(blob)
        if exp is not None and now >= exp:
            continue
        token = blob_access_token(blob)
        if not token:
            continue
        if blob != stored_blob and not _token_matches_entry_identity(token, e):
            continue
        try:
            usage = fetch_usage(token)
        except PlanCanceled:
            if not e.get("plan_canceled_at"):
                e["plan_canceled_at"] = now
                _persist_plan_canceled(label, True)
            continue
        if usage is None:
            failed += 1
            continue
        if e.pop("plan_canceled_at", None):
            _persist_plan_canceled(label, False)
        fresh[f"{e.get('email')}|{e.get('org_uuid')}"] = usage_to_reset_row(
            e.get("email"), e.get("org_uuid"), usage, now
        )
    merge_reset_rows(fresh)
    if failed and not fresh:
        raise AccountsError(f"usage poll failed for {failed} account(s)")
    if failed:
        print(f"accounts: usage poll failed for {failed} account(s)", file=sys.stderr)
    return len(fresh)


def has_five_hour_limit(row: dict) -> bool:
    # A poll of an account without the limit reports five_hour as null, whatever its plan.
    # A row no poll has written is unknown, not unlimited.
    return row.get("five_hour_pct") is not None or row.get("last_seen") is None


def route_rows(
    blobs: dict, active_label: str | None, now_ts: float, reopened_s: float = REOPENED_S
) -> list[dict]:
    """One row per stored account: label, effective pcts (reset-aware, from the
    board the poll just refreshed), staleness of that estimate, whether its
    cred is expired, whether it's the live account. Sorted best-first: most
    binding-window runway (lowest worst-of-5h/7d), freshest 5h as tiebreak;
    rows missing a rate axis are unpickable (_rate_eligible) and sort last."""
    resets = load_resets()
    session_limits = load_session_limits(now_ts)
    to_wall = run_to_wall_patterns()
    last_resort_labels = last_resort_patterns()
    # Being paced does not lift a last-resort account's weekly stop; only its own name in ACCOUNTS_RUN_TO_WALL does.
    last_resort_to_wall = named_to_wall() if last_resort_labels else []
    rows = []
    for label, e in (blobs.get("accounts") or {}).items():
        key = f"{e.get('email')}|{e.get('org_uuid')}"
        row = resets_row(resets, e.get("email"), e.get("org_uuid"))
        effs = effective_pcts(row, now_utc(), reopened_s)
        five_hour_limited = has_five_hour_limit(row)
        if not five_hour_limited:
            effs["five_hour"] = 0.0
        if key in session_limits:
            effs["five_hour"] = 100.0
            five_hour_limited = True
        if f"{key}|fable" in session_limits:
            effs["fable"] = 100.0
        last_seen = row.get("last_seen")
        canceled = bool(e.get("plan_canceled_at"))
        seven_day_reset = parse_iso(row.get("seven_day_reset"))
        is_last = matches_any(label, last_resort_labels)
        rows.append(
            {
                "label": label,
                "email": e.get("email"),
                "five_hour": effs["five_hour"],
                "five_hour_limited": five_hour_limited,
                "seven_day": effs["seven_day"],
                "seven_day_resets_at": None if seven_day_reset is None else seven_day_reset.timestamp(),
                "seven_day_cap": weekly_ceiling(label, last_resort_to_wall if is_last else to_wall),
                "last_resort": is_last,
                "fable": effs["fable"],
                # A canceled plan routes like a dead login; renderers name it apart.
                "expired": canceled or entry_needs_login(e, now_ts),
                "canceled": canceled,
                "active": label == active_label,
                "stale": not last_seen or (now_ts - last_seen) > STALE_AFTER_S,
            }
        )
    rows.sort(
        key=lambda r: (
            r["five_hour"] is None or r["seven_day"] is None,
            binding_pct(r["five_hour"], r["seven_day"]),
            float("inf") if r["five_hour"] is None else r["five_hour"],
            r["label"],
        )
    )
    return rows


def _snapshot_window(
    used_pct: object,
    resets_at: object,
    observed_at: object,
    now_ts: float,
    *,
    hard_limited: bool = False,
) -> dict:
    try:
        used = float(used_pct) if used_pct is not None else None
    except (TypeError, ValueError):
        used = None
    try:
        observed = float(observed_at) if observed_at is not None else None
    except (TypeError, ValueError):
        observed = None
    reset_text = resets_at if isinstance(resets_at, str) else None
    reset = parse_iso(reset_text)
    reset_ts = reset.timestamp() if reset is not None else None
    pending_reset = bool(
        reset_ts is not None
        and now_ts >= reset_ts
        and (observed is None or observed < reset_ts)
    )
    if reset_ts is not None and now_ts >= reset_ts and not pending_reset and used is not None:
        used = 0.0
    if hard_limited:
        used = 100.0
    return {
        "used_pct": used,
        "resets_at": reset_text,
        "observed_at": observed,
        "stale": observed is None or now_ts - observed > STALE_AFTER_S,
        "pending_reset": pending_reset,
    }


def _snapshot_scoped_limits(row: dict) -> list[dict]:
    scoped = row.get("scoped_limits")
    if isinstance(scoped, list):
        return [limit for limit in scoped if isinstance(limit, dict)]
    if any(row.get(key) is not None for key in ("fable_pct", "fable_reset", "fable_label")):
        return [
            {
                "kind": "weekly_scoped",
                "label": row.get("fable_label"),
                "used_pct": row.get("fable_pct"),
                "resets_at": row.get("fable_reset"),
            }
        ]
    return []


def _previous_snapshot() -> dict | None:
    try:
        snapshot = json.loads(SNAPSHOT_PATH.read_text())
    except (OSError, json.JSONDecodeError):
        return None
    return snapshot if isinstance(snapshot, dict) else None


def _snapshot_previous_success() -> int | None:
    snapshot = _previous_snapshot()
    if snapshot is None:
        return None
    health = snapshot.get("health")
    value = health.get("last_success_at") if isinstance(health, dict) else None
    return int(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def write_statusline_snapshot(blobs: dict, *, error: str | None) -> dict:
    now_ts = int(time.time())
    _migrate_mode_store()
    mode, global_generation = _routed_global_mode(pins_enabled())
    declared = declared_labels(blobs)
    mode_label = mode.get("label")
    if mode_label not in declared:
        mode_label = None
    resets = load_resets()
    session_limits = load_session_limits(now_ts)
    lease_counts: dict[str, int] = {}
    for lease in load_session_leases(now_ts):
        label = lease.get("label")
        if label in declared:
            lease_counts[label] = lease_counts.get(label, 0) + 1
    previous = _previous_snapshot()
    previous_accounts = previous.get("accounts") if isinstance(previous, dict) else None
    accounts_snapshot: dict[str, dict] = (
        dict(previous_accounts)
        if error is not None and isinstance(previous_accounts, dict)
        else {}
    )
    for label, entry in (blobs.get("accounts") or {}).items():
        if not isinstance(entry, dict):
            continue
        email = entry.get("email")
        org_uuid = entry.get("org_uuid")
        key = f"{email}|{org_uuid}"
        row = resets_row(resets, email, org_uuid)
        observed_at = row.get("last_seen")
        scoped_snapshot = []
        scoped_hard_limit = f"{key}|fable" in session_limits
        raw_scoped = _snapshot_scoped_limits(row)
        for limit in raw_scoped:
            label_text = limit.get("label")
            matches_detected_limit = bool(
                scoped_hard_limit
                and (
                    len(raw_scoped) == 1
                    or (isinstance(label_text, str) and "fable" in label_text.lower())
                )
            )
            window = _snapshot_window(
                limit.get("used_pct"),
                limit.get("resets_at"),
                observed_at,
                now_ts,
                hard_limited=matches_detected_limit,
            )
            scoped_snapshot.append(
                {
                    "kind": str(limit.get("kind") or ""),
                    "label": label_text if isinstance(label_text, str) else None,
                    **window,
                }
            )
        accounts_snapshot[label] = {
            "five_hour": _snapshot_window(
                row.get("five_hour_pct"),
                row.get("five_hour_reset"),
                observed_at,
                now_ts,
                hard_limited=key in session_limits,
            ),
            "seven_day": _snapshot_window(
                row.get("seven_day_pct"),
                row.get("seven_day_reset"),
                observed_at,
                now_ts,
            ),
            "scoped": scoped_snapshot,
            "expired": entry_needs_login(entry, now_ts),
            "canceled": bool(entry.get("plan_canceled_at")),
            "live_leases": lease_counts.get(label, 0),
        }
    last_success = _snapshot_previous_success()
    if error is None:
        last_success = now_ts
    snapshot = {
        "version": 1,
        "generated_at": now_ts,
        "health": {
            "last_success_at": last_success,
            "error": error,
        },
        "mode": {
            "mode": mode["mode"],
            "label": mode_label,
            "global_generation": global_generation,
        },
        "accounts": accounts_snapshot,
    }
    rows = route_rows(blobs, None, now_ts)
    pace = pacing_today(rows, now_ts)
    if pace is not None:
        snapshot["pacing"] = {
            "patterns": paced_patterns(),
            "budget": round(pace.budget, 2),
            "burned": round(pace.burned, 2),
            "closed": pace.closed,
            "draining": sorted(map(pool_name, pace.draining)),
            "runs_to_wall": sorted(map(pool_name, pace.to_wall)),
            "shares": {
                pool_name(key): {
                    "burned": round(burned, 2),
                    "share": round(share, 2),
                }
                for key, (burned, share, _) in pace.standing.items()
            },
            "fallback": pace.fallback,
            "since": int(pace.since),
            "until": int(pace.day_end),
            "problem": pace.problem,
            "takes_work": paced_takes_work(rows, pace, now_ts),
        }
    _write_0600(SNAPSHOT_PATH, json.dumps(snapshot, indent=2, sort_keys=True) + "\n")
    return snapshot


def binding_pct(*pcts: float | None) -> float:
    """Worst usage across the windows that gate a session — the account's real
    runway is 100 minus this. Unknown axes are ignored; all-unknown sorts last."""
    known = [p for p in pcts if p is not None]
    return max(known) if known else float("inf")


def _rate_eligible(
    five_hour: float | None, seven_day: float | None, seven_day_cap: float | None = None
) -> bool:
    """Usable for general work: headroom on BOTH rate windows. A maxed weekly
    blocks requests as hard as a maxed 5h, so an escape target must clear both
    or the switch just re-walls you (and, escaping onto the other axis's wall,
    ping-pongs). None on either axis is unknown → ineligible."""
    return (
        five_hour is not None
        and five_hour < RATE_CAP_PCT
        and seven_day is not None
        and seven_day < (SEVEN_DAY_CAP_PCT if seven_day_cap is None else seven_day_cap)
    )


def takes_general_work(row: dict) -> bool:
    """A board row clears the ceilings for receiving general work, its own weekly ceiling included."""
    return _rate_eligible(row["five_hour"], row["seven_day"], row.get("seven_day_cap", SEVEN_DAY_CAP_PCT))


def named_to_wall() -> list[str]:
    """Label patterns from ACCOUNTS_RUN_TO_WALL: accounts that burn their whole week. A paced one,
    by its board name (a Codex account reads `<label>-codex`), drains to its wall unpaced."""
    return _conf_var("ACCOUNTS_RUN_TO_WALL").split()


def run_to_wall_patterns() -> list[str]:
    """Accounts that take work until their week is spent rather than stopping at SEVEN_DAY_CAP_PCT:
    the ones ACCOUNTS_RUN_TO_WALL names, and the paced accounts, which are paced to use all of it."""
    return named_to_wall() + paced_patterns()


def matches_any(label: str, patterns: list[str]) -> bool:
    return any(fnmatch.fnmatchcase(label, pattern) for pattern in patterns)


def weekly_ceiling(label: str, patterns: list[str]) -> float:
    """The weekly use at which LABEL stops taking work: its wall when PATTERNS name it."""
    return SESSION_HARD_LIMIT_PCT if matches_any(label, patterns) else SEVEN_DAY_CAP_PCT


# ── last resort ───────────────────────────────────────────────────────────
# ACCOUNTS_LAST names accounts that take a session only once no other Claude account can: each is at
# its five-hour or weekly wall, signed out or excluded. An account that is only past its paced share
# of today still has quota, so it goes first. A reading that is missing or stale proves nothing and
# keeps the last resort closed.


def last_resort_patterns() -> list[str]:
    """Label patterns from ACCOUNTS_LAST; empty when unset."""
    raw = _read_conf_var("ACCOUNTS_LAST")
    if raw is None:
        # A busy machine can time that read out, and read as unset it would open the account to all work.
        try:
            lines = re.findall(r"^ACCOUNTS_LAST=[\"']?([^\"'\n#]*)", CONF_PATH.read_text(), re.MULTILINE)
        except OSError:
            lines = []
        raw = lines[-1] if lines else ""
    return raw.split()


def is_last_resort(label: str) -> bool:
    return matches_any(label, last_resort_patterns())


@dataclass(frozen=True)
class LastResort:
    labels: frozenset[str]
    # Every other account is out; whether a last-resort one can then take the session is OPEN.
    others_out: bool
    open: bool
    why: str
    # What new work is kept off: the last-resort accounts while closed. Once open, the others, since a
    # Fable pick reads only the Fable window and would land on one that is at its wall.
    held_back: frozenset[str]


def can_take_session(row: dict) -> bool:
    """Whether the router could place a general session on ROW: under the ceilings for receiving
    work, or, with no account under them, short of the hard wall and of its own weekly stop."""
    if row["expired"] or row.get("stale") or row["five_hour"] is None or row["seven_day"] is None:
        return False
    week_bar = min(HARD_WALL_PCT, row.get("seven_day_cap", SEVEN_DAY_CAP_PCT))
    return takes_general_work(row) or (row["five_hour"] < HARD_WALL_PCT and row["seven_day"] < week_bar)


def last_resort(rows: list[dict]) -> LastResort | None:
    """Whether the last-resort accounts among ROWS, the whole board, are open; None with none."""
    last = [row for row in rows if row.get("last_resort")]
    if not last:
        return None
    labels = frozenset(row["label"] for row in last)
    excluded = excluded_labels()
    others = [
        row for row in rows if row["label"] not in labels and row["label"] not in excluded and not row["expired"]
    ]
    unread = sorted(
        row["label"] for row in others if row.get("stale") or row["five_hour"] is None or row["seven_day"] is None
    )
    with_quota = sorted(row["label"] for row in others if can_take_session(row))
    ready = {row["label"] for row in last if row["label"] not in excluded and can_take_session(row)}
    others_out = not with_quota and not unread
    if with_quota:
        why = f"{', '.join(with_quota)} still {'has' if len(with_quota) == 1 else 'have'} quota"
    elif unread:
        why = f"no fresh reading of {', '.join(unread)}"
    elif ready:
        why = "every other Claude account is at its wall, signed out or excluded"
    else:
        why = "the others are out, and so is it: at its own stop, signed out, excluded or not freshly read"
    is_open = others_out and bool(ready)
    held_back = frozenset(row["label"] for row in rows) - ready if is_open else labels
    return LastResort(labels, others_out, is_open, why, held_back)


def describe_last_resort(last: LastResort) -> str:
    return f"last resort: {' '.join(sorted(last.labels))} — {'open' if last.open else 'closed'}: {last.why}"


def load_token_vault() -> dict:
    try:
        return json.loads(TOKEN_VAULT_PATH.read_text())
    except (OSError, json.JSONDecodeError):
        return {"version": 1, "tokens": {}}


def save_token_vault(vault: dict) -> None:
    TOKEN_VAULT_PATH.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(TOKEN_VAULT_PATH.parent, 0o700)
    tmp = TOKEN_VAULT_PATH.with_suffix(".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(json.dumps(vault, indent=2, sort_keys=True) + "\n")
    os.replace(tmp, TOKEN_VAULT_PATH)


def token_for(vault: dict, label: str, now_ts: float) -> str | None:
    entry = (vault.get("tokens") or {}).get(label)
    if not entry:
        return None
    if now_ts >= entry.get("expires_at", 0):
        return None
    return entry.get("token")


def pick_route(rows: list[dict], vault: dict, excludes: set[str], now_ts: float, pin: str | None):
    """Best-headroom row that has a live minted token. `pin` forces a label.
    Returns (label, token) or None."""
    for row in rows:
        if pin is not None and row["label"] != pin:
            continue
        if pin is None and (row["label"] in excludes or row["expired"]):
            continue
        token = token_for(vault, row["label"], now_ts)
        if token:
            return row["label"], token
    return None


def pick_profile_route(
    rows: list[dict],
    excludes: set[str],
    pin: str | None,
    *,
    require_fable: bool = False,
    force_pin: bool = False,
    sessions: dict[str, int] | None = None,
) -> str | None:
    if force_pin and pin is not None:
        for row in rows:
            if row["label"] != pin or row["expired"]:
                continue
            if require_fable and not fable_eligible(
                row["five_hour"],
                row["seven_day"],
                row["fable"],
            ):
                return None
            return row["label"]
        return None
    ordered = rows
    if pin is not None:
        ordered = sorted(rows, key=lambda row: row["label"] != pin)
    for row in ordered:
        if row["expired"]:
            continue
        if row.get("stale"):
            continue
        if row["label"] in excludes:
            continue
        if require_fable:
            if not fable_eligible(
                row["five_hour"],
                row["seven_day"],
                row["fable"],
            ):
                continue
        elif not takes_general_work(row):
            continue
        return row["label"]
    if require_fable:
        return None
    return _most_headroom(ordered, excludes, require_fable=False, sessions=sessions)


def _most_headroom(
    rows: list[dict],
    excludes: set[str],
    *,
    require_fable: bool,
    sessions: dict[str, int] | None = None,
) -> str | None:
    """Last resort when every account trips a ceiling: the one with the most
    runway per live session still beats refusing to route. Only genuinely walled
    accounts (>= HARD_WALL_PCT on an axis they need) stay unpickable."""

    def usable(row: dict) -> bool:
        axes = [row["five_hour"], row["seven_day"]]
        if require_fable:
            axes.append(row["fable"])
        return all(pct is not None and pct < HARD_WALL_PCT for pct in axes)

    candidates = [
        row
        for row in rows
        if not row["expired"]
        and not row.get("stale")
        and row["label"] not in excludes
        and usable(row)
    ]
    if not candidates:
        return None
    return min(
        candidates,
        key=lambda row: (
            ((sessions or {}).get(row["label"], 0) + 1)
            / (HARD_WALL_PCT - binding_pct(row["five_hour"], row["seven_day"])),
            row["fable"] if require_fable and row["fable"] is not None else 0.0,
            row["label"],
        ),
    )["label"]


def rank_profile_rows(
    rows: list[dict],
    *,
    require_fable: bool = False,
    order: list[str] | None = None,
    pace: Pace | None = None,
    sessions: dict[str, int] | None = None,
) -> list[dict]:
    def score(row: dict) -> tuple:
        if require_fable:
            return _fable_rank(row)
        return (
            crowding(row, sessions),
            binding_pct(row["five_hour"], row["seven_day"]),
            float("inf") if row["five_hour"] is None else row["five_hour"],
            row["label"],
        )

    ranked = in_route_order(sorted(rows, key=score), order)
    if require_fable or pace is None:
        return ranked
    return paced_first(ranked, pace, sessions)


# ── pacing ────────────────────────────────────────────────────────────────
# ACCOUNTS_PACED names accounts a machine spends to empty by their weekly resets, Claude and Codex
# alike. Each local day every one of them gets its own share, in points of weekly allowance (one
# point is 1% of an account's week): what it has left, spread over the hours to its reset less a
# lead (ACCOUNTS_PACED_LEAD_HOURS) by how much work the machine does in each hour, today's part of
# it. An account leads for new work while it is short of its share and has room for the sessions it
# holds; past its share, new work goes to the machine's other accounts, and sessions already running
# on it finish there. An account in the last hours of its week (ACCOUNTS_PACED_DRAIN_HOURS) is
# drained instead: it leads the others and takes work whatever it has burned, since what it leaves
# is lost at its reset. When no other account can take a Claude session, the pool takes it again.
# Bad data leaves routing as if unpaced.

PACING_PATH = HOME / ".accounts" / "pacing.json"
PACING_LOCK_PATH = HOME / ".accounts" / "pacing.lock"
# One line per finished day: that day's ledger, each account's first and last reading and its share.
PACING_HISTORY_PATH = HOME / ".accounts" / "pacing-history.jsonl"
DRAIN_HOURS_DEFAULT = 24.0
HOME_ZONE = "America/Los_Angeles"
# A Codex account's key in the pool: a Claude label holds no colon, so the two never collide.
CODEX_POOL_PREFIX = "codex:"
# How far ahead of now a Codex account's share opens; see Pace.due.
CODEX_DUE_AHEAD_S = 3 * 3600.0
WEEK_S = 7 * 24 * 3600.0
# A weekly reset time that moves later by more than this, with use dropping, is a week reset early.
# Polls move it by about a second; an early reset moves it by however long the week had run.
EARLY_RESET_MIN_S = 3600.0


@dataclass(frozen=True)
class Pace:
    labels: frozenset[str]
    budget: float
    burned: float
    since: float
    day_end: float
    problem: str | None = None
    # Each counted account's burn today, its share of today, and when its week resets.
    standing: dict[str, tuple[float, float, float]] = field(default_factory=dict)
    # The counted accounts in the last hours of their week, which their share never holds back.
    draining: frozenset[str] = frozenset()
    # The draining accounts ACCOUNTS_RUN_TO_WALL names, burning their whole week on purpose.
    to_wall: frozenset[str] = frozenset()
    # No paced Claude account and no other account can take a Claude session: the paced Claude
    # accounts take work again rather than leave it with nowhere to run.
    fallback: bool = False
    # The part of its share each Codex account may have burned by now: no session room holds its
    # passes back, so a share open all day would let a morning's passes burn the whole day's.
    due: dict[str, float] = field(default_factory=dict)

    def short(self, key: str) -> bool:
        """Whether KEY is short of its own share of today, or a Codex account of what it is due."""
        burned, share, _ = self.standing.get(key, (0.0, 0.0, 0.0))
        return burned < self.due.get(key, share)

    @property
    def closed(self) -> bool:
        """Every account has used its own share of today."""
        return self.problem is None and not any(map(self.short, self.standing))

    def takes(self, key: str) -> bool:
        """Whether the pace lets KEY take work: KEY is short of its own share of today or draining,
        or, for a Claude account, no other account can take the session. Each account stops at its
        own share, so one the router prefers, as ACCOUNTS_PREFER=codex does, cannot use up the
        others' days."""
        if self.problem is not None or key not in self.labels:
            return False
        lifted = self.fallback and not key.startswith(CODEX_POOL_PREFIX)
        return self.short(key) or key in self.draining or lifted

    def leads(self, row: dict) -> bool:
        return self.takes(row["label"]) and takes_general_work(row)

    def lead_order(self, key: str) -> tuple:
        """Where a paced account that can take work stands in line: one that is draining first,
        soonest reset first, since what it leaves is lost; then the rest, the furthest behind its
        share of today first. Ties, and an account with no share, go by soonest reset."""
        burned, share, resets_at = self.standing[key]
        if key in self.draining:
            return (0, 0.0, resets_at)
        return (1, burned / share if share > 0 else math.inf, resets_at)


def paced_patterns() -> list[str]:
    """Label patterns from ACCOUNTS_PACED; empty, and pacing off, when unset."""
    return _conf_var("ACCOUNTS_PACED").split()


def paced_drain_s() -> float:
    """How long before its weekly reset a paced account is drained, from ACCOUNTS_PACED_DRAIN_HOURS."""
    return max(0.0, _conf_float("ACCOUNTS_PACED_DRAIN_HOURS", DRAIN_HOURS_DEFAULT)) * 3600.0


def _conf_float(name: str, default: float) -> float:
    raw = _conf_var(name).strip()
    try:
        return float(raw) if raw else default
    except ValueError:
        return default


def paced_demand() -> Demand:
    """How the work falls across the week, from ACCOUNTS_PACED_WEEKEND, ACCOUNTS_PACED_NIGHT and
    ACCOUNTS_PACED_NIGHT_HOURS (`<from>-<to>`, local o'clock)."""
    night_from, night_to = DEMAND_DEFAULT.night_from, DEMAND_DEFAULT.night_to
    raw = _conf_var("ACCOUNTS_PACED_NIGHT_HOURS").strip()
    if re.fullmatch(r"\d{1,2}-\d{1,2}", raw):
        first, last = (int(part) for part in raw.split("-"))
        if first <= 23 and last <= 23:
            night_from, night_to = first, last
    return Demand(
        weekend=max(0.0, _conf_float("ACCOUNTS_PACED_WEEKEND", DEMAND_DEFAULT.weekend)),
        night=max(0.0, _conf_float("ACCOUNTS_PACED_NIGHT", DEMAND_DEFAULT.night)),
        night_from=night_from,
        night_to=night_to,
    )


def paced_lead_s() -> float:
    """How long before its weekly reset a paced account is paced to run out, from ACCOUNTS_PACED_LEAD_HOURS."""
    return max(0.0, _conf_float("ACCOUNTS_PACED_LEAD_HOURS", LEAD_HOURS_DEFAULT)) * 3600.0


def pacing_excludes(pace: Pace | None) -> set[str]:
    """The paced accounts the pace holds back from new work: each one that has used its share of
    today, unless it is draining, and none while the machine's other accounts are all walled."""
    if pace is None or pace.problem is not None:
        return set()
    return {key for key in pace.labels if not pace.takes(key)}


def paced_out_codex(pace: Pace | None) -> set[str]:
    """The Codex labels of the paced accounts the pace holds back from new work."""
    return {
        key.removeprefix(CODEX_POOL_PREFIX)
        for key in pacing_excludes(pace)
        if key.startswith(CODEX_POOL_PREFIX)
    }


def pool_name(key: str) -> str:
    """A pool member as the board names it: a Codex account reads `<label>-codex`."""
    if key.startswith(CODEX_POOL_PREFIX):
        return f"{key.removeprefix(CODEX_POOL_PREFIX)}-codex"
    return key


def codex_paced_rows(patterns: list[str], now: float) -> list[dict]:
    """This machine's Codex accounts the patterns name, as pool rows. Their week is the usage
    window that spans one, from the last good reading, which counts as long as a Claude account's
    does; they take work only as the Codex router would route to them. One that needs a login is
    left out."""
    usage = codex_accounts.load_usage()
    rows = []
    for label in sorted(codex_accounts.load_registry()):
        reading = usage.get(label) or {}
        if not any(fnmatch.fnmatchcase(label, pattern) for pattern in patterns):
            continue
        if reading.get("error") == codex_accounts.LOGIN_REQUIRED:
            continue
        figure = codex_accounts.last_good(reading)
        week = codex_accounts.weekly_window(figure or {}) or {}
        rows.append(
            {
                "label": CODEX_POOL_PREFIX + label,
                "seven_day": week.get("used_percent"),
                "seven_day_resets_at": week.get("resets_at"),
                "stale": figure is None or now - float(figure["fetched_at"]) > STALE_AFTER_S,
                "takes_work": codex_accounts.takes_work(reading, now),
            }
        )
    return rows


def paced_lead(claude_rows: list[dict], codex_rows: list[dict], pace: Pace | None) -> str | None:
    """`claude <label>` or `codex <label>`: the paced account that can take work and stands first
    in the pace's order; None while the pool is spent or not pacing."""
    if pace is None or pace.problem is not None:
        return None
    candidates = [
        (pace.lead_order(row["label"]), "claude", row["label"])
        for row in claude_rows
        if pace.leads(row)
    ]
    candidates += [
        (pace.lead_order(row["label"]), "codex", row["label"].removeprefix(CODEX_POOL_PREFIX))
        for row in codex_rows
        if row["takes_work"] and pace.takes(row["label"])
    ]
    if not candidates:
        return None
    _, kind, label = min(candidates)
    return f"{kind} {label}"


def paced_takes_work(rows: list[dict], pace: Pace, now: float) -> dict[str, bool]:
    """Each member of today's pool by its board name, and whether the router would give it work
    now. Empty while the pace has a problem, since routing then runs as if unpaced."""
    if pace.problem is not None:
        return {}
    takes_work = {row["label"]: pace.leads(row) for row in rows if row["label"] in pace.labels}
    for row in codex_paced_rows(paced_patterns(), now):
        if row["label"] in pace.labels:
            takes_work[pool_name(row["label"])] = pace.takes(row["label"]) and row["takes_work"]
    return takes_work


def leads_now(pace: Pace, row: dict, sessions: dict[str, int] | None) -> bool:
    """Whether a paced account goes ahead of the route order for the next session: the pace lets it
    take work and it has SPILL_ROOM_PER_SESSION of room for each session it would then hold. Past
    that it takes work in its route group like any other account, so the team windows do not fill
    together and send their crowds to the same place at once."""
    return pace.leads(row) and headroom(row) / ((sessions or {}).get(row["label"], 0) + 1) >= SPILL_ROOM_PER_SESSION


def paced_first(rows: list[dict], pace: Pace, sessions: dict[str, int] | None = None) -> list[dict]:
    """ROWS with the paced accounts that lead in front, by the pace's tiers, the least crowded
    first within a tier."""

    def key(row: dict) -> tuple:
        if not leads_now(pace, row, sessions):
            return (1,)
        tier, *rest = pace.lead_order(row["label"])
        return (0, tier, crowding(row, sessions), *rest)

    return sorted(rows, key=key)


def headroom(row: dict) -> float:
    """How far ROW is from where it stops taking work, on the tighter of its windows: RATE_CAP_PCT
    on the five-hour one, and its own weekly ceiling. Negative past either; minus infinity unknown."""
    if row["five_hour"] is None or row["seven_day"] is None:
        return float("-inf")
    return min(RATE_CAP_PCT - row["five_hour"], row.get("seven_day_cap", SEVEN_DAY_CAP_PCT) - row["seven_day"])


def crowding(row: dict, sessions: dict[str, int] | None) -> float:
    """Live sessions on ROW's account per point of its headroom, the one being placed included
    (SESSIONS, label -> count). Least crowded first spreads a crowd placed between two polls, which
    move no figure, over every account with room instead of piling it onto the one with the most."""
    return ((sessions or {}).get(row["label"], 0) + 1) / max(headroom(row), 1e-9)


def lease_counts(leases: list[dict], skip_pid: int | None = None) -> dict[str, int]:
    """Live sessions per account, leaving out SKIP_PID's own, which is the session being placed."""
    counts: dict[str, int] = {}
    for lease in leases:
        if lease.get("pid") != skip_pid and isinstance(lease.get("label"), str):
            counts[lease["label"]] = counts.get(lease["label"], 0) + 1
    return counts


def pacing_zone():
    """The zone the status line shows times in, never a box's UTC clock: STATUSLINE_TZ,
    ~/.claude/statusline-tz, TZ, else HOME_ZONE, as statusline.sh reads it."""
    name = os.environ.get("STATUSLINE_TZ", "").strip()
    tz_file = HOME / ".claude" / "statusline-tz"
    if not name and tz_file.exists():
        name = "".join(tz_file.read_text().split())
    return ZoneInfo(name or os.environ.get("TZ", "").strip() or HOME_ZONE)


def local_day(now: float, zone) -> tuple[str, float, float]:
    """The local date holding NOW, and the epochs of its midnight and the next one."""
    today = datetime.fromtimestamp(now, zone).date()
    start = datetime.combine(today, datetime.min.time(), tzinfo=zone)
    end = datetime.combine(today + timedelta(days=1), datetime.min.time(), tzinfo=zone)
    return today.isoformat(), start.timestamp(), end.timestamp()


@dataclass(frozen=True)
class Demand:
    """How much work the machine does in a local hour, against a weekday daytime hour's 1: a weekend
    hour weighs WEEKEND, a night hour (NIGHT_FROM to NIGHT_TO o'clock) NIGHT, a weekend night both."""

    weekend: float = 1.0
    night: float = 1.0
    night_from: int = 0
    night_to: int = 0

    def at(self, moment: datetime) -> float:
        hour = moment.hour
        if self.night_from <= self.night_to:
            is_night = self.night_from <= hour < self.night_to
        else:
            is_night = hour >= self.night_from or hour < self.night_to
        return (self.weekend if moment.weekday() >= 5 else 1.0) * (self.night if is_night else 1.0)

    def span(self, start: float, end: float, zone) -> float:
        """The work the hours from START to END hold, in weekday daytime hours."""
        total = 0.0
        moment = start
        while moment < end:
            # Whole hours on the epoch are whole local hours in any zone with a whole-hour offset.
            step_end = min(end, (math.floor(moment / 3600.0) + 1) * 3600.0)
            total += (step_end - moment) / 3600.0 * self.at(datetime.fromtimestamp(moment, zone))
            moment = step_end
        return total


EVEN_DEMAND = Demand()
# Set from this machine's measured work by hour, and the lead by replaying a week of it; see docs/accounts.md.
DEMAND_DEFAULT = Demand(weekend=0.05, night=0.15, night_from=2, night_to=10)
LEAD_HOURS_DEFAULT = 18.0


def _paced_window(
    start: float,
    start_pct: float,
    pct: float,
    resets_at: float,
    day_end: float,
    zone=timezone.utc,
    demand: Demand = EVEN_DEMAND,
    lead_s: float = 0.0,
) -> dict:
    """Today's share of one weekly window: what it has left at START, spread over the hours to LEAD_S
    before its reset by the work each hour holds, so today gets the part its own hours are worth."""
    finish = resets_at - lead_s
    whole = demand.span(start, finish, zone)
    covered = 1.0 if day_end >= finish or whole <= 0 else demand.span(start, day_end, zone) / whole
    return {
        "from": start,
        "start_pct": start_pct,
        "last_pct": pct,
        "resets_at": resets_at,
        "share": max(0.0, 100.0 - start_pct) * covered,
    }


def advance_pacing(
    ledger: dict | None,
    rows: list[dict],
    now: float,
    zone,
    drain_s: float = DRAIN_HOURS_DEFAULT * 3600.0,
    demand: Demand = EVEN_DEMAND,
    lead_s: float = 0.0,
    to_wall: list[str] | None = None,
) -> tuple[dict, Pace]:
    """Today's ledger once ROWS, the paced accounts that can take work, are read into it, and
    the pace it gives. A ledger from another day starts over. An account whose week ends within
    DRAIN_S, or whose board name a TO_WALL pattern matches, is draining: its share is all its week
    had left when today's count of it began. A stale figure at the wall still counts, since a
    week's figure cannot fall before its reset."""
    day, _, day_end = local_day(now, zone)
    if ledger is not None and ledger.get("day") == day:
        ledger = copy.deepcopy(ledger)
    else:
        ledger = {"version": 1, "day": day, "accounts": {}}
    windows_by_label = ledger["accounts"]
    counted: list[str] = []
    unknown: list[str] = []
    for row in rows:
        label, pct, resets_at = row["label"], row["seven_day"], row.get("seven_day_resets_at")
        windows = windows_by_label.get(label)
        at_wall = pct is not None and pct >= 100.0 and resets_at is not None and resets_at > now
        stale = row.get("stale") and not at_wall
        if stale or pct is None or resets_at is None or (not windows and resets_at <= now):
            unknown.append(label)
            continue
        if not windows:
            windows_by_label[label] = [_paced_window(now, pct, pct, resets_at, day_end, zone, demand, lead_s)]
        elif windows[-1]["resets_at"] <= now < resets_at:
            # The week turned over today: a fresh allowance, counted from the moment it began.
            windows.append(_paced_window(windows[-1]["resets_at"], 0.0, pct, resets_at, day_end, zone, demand, lead_s))
        elif now < windows[-1]["resets_at"]:
            last = windows[-1]
            if resets_at > last["resets_at"] + EARLY_RESET_MIN_S and pct < last["last_pct"]:
                # The week was reset early, as a banked reset does: a fresh allowance from that moment.
                windows.append(_paced_window(resets_at - WEEK_S, 0.0, pct, resets_at, day_end, zone, demand, lead_s))
            else:
                last["last_pct"] = max(last["last_pct"], pct)
        counted.append(label)
    burning = frozenset(
        label for label in counted
        if any(fnmatch.fnmatchcase(pool_name(label), pattern) for pattern in to_wall or [])
    )
    draining = burning | frozenset(
        label for label in counted if windows_by_label[label][-1]["resets_at"] - now <= drain_s
    )

    def share(label: str) -> float:
        *earlier, last = windows_by_label[label]
        last_share = max(0.0, 100.0 - last["start_pct"]) if label in draining else last["share"]
        return sum(window["share"] for window in earlier) + last_share

    standing = {
        label: (
            sum(max(0.0, window["last_pct"] - window["start_pct"]) for window in windows_by_label[label]),
            share(label),
            windows_by_label[label][-1]["resets_at"],
        )
        for label in counted
    }

    def due(label: str) -> float:
        start = windows_by_label[label][0]["from"]
        whole = demand.span(start, day_end, zone)
        part = demand.span(start, min(now + CODEX_DUE_AHEAD_S, day_end), zone)
        return standing[label][1] * part / whole if whole > 0 else standing[label][1]

    problem = None
    if unknown:
        problem = f"no fresh weekly figure for {', '.join(sorted(map(pool_name, unknown)))}"
    elif not rows:
        problem = "no paced account can take work"
    pace = Pace(
        labels=frozenset(row["label"] for row in rows),
        budget=sum(share for _, share, _ in standing.values()),
        burned=sum(burned for burned, _, _ in standing.values()),
        since=min((window["from"] for label in counted for window in windows_by_label[label]), default=now),
        day_end=day_end,
        problem=problem,
        standing=standing,
        draining=draining,
        to_wall=burning,
        due={label: due(label) for label in counted if label.startswith(CODEX_POOL_PREFIX) and label not in draining},
    )
    return ledger, pace


def _load_pacing() -> dict | None:
    try:
        ledger = json.loads(PACING_PATH.read_text())
    except FileNotFoundError:
        return None
    except json.JSONDecodeError:
        _preserve_corrupt(PACING_PATH)
        return None
    return ledger if isinstance(ledger, dict) else None


def pacing_today(rows: list[dict] | None = None, now: float | None = None) -> Pace | None:
    """Today's pace for this machine's paced accounts, with the ledger brought up to date; None
    with pacing off. A failure to read the board or the ledger gives a pace with a problem."""
    patterns = paced_patterns()
    if not patterns:
        return None
    now = time.time() if now is None else now
    try:
        if rows is None:
            rows = route_rows(load_blobs(), None, now)
        excludes = excluded_labels()
        paced = [
            row
            for row in rows
            if matches_any(row["label"], patterns)
            and not row.get("last_resort")
            and not row["expired"]
            and row["label"] not in excludes
        ] + codex_paced_rows(patterns, now)
        PACING_LOCK_PATH.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with open(PACING_LOCK_PATH, "a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            ledger = _load_pacing()
            updated, pace = advance_pacing(
                ledger, paced, now, pacing_zone(), paced_drain_s(), paced_demand(), paced_lead_s(), named_to_wall()
            )
            others = [
                row for row in rows
                if row["label"] not in pace.labels and not row["expired"] and row["label"] not in excludes
            ]
            # A last-resort account waits for the paced ones, so it never stands in for them here, and
            # neither does an account whose stale reading keeps new work off it.
            waits_last = any(row.get("last_resort") for row in rows)

            def takes_now(row: dict) -> bool:
                return takes_general_work(row) and not (waits_last and (row.get("last_resort") or row.get("stale")))

            # Judged on the Claude accounts alone: a Codex share left over cannot run a Claude session.
            claude_open = any(
                pace.takes(row["label"]) and takes_now(row)
                for row in paced
                if not row["label"].startswith(CODEX_POOL_PREFIX)
            )
            if pace.problem is None and not claude_open and others and not any(map(takes_now, others)):
                pace = replace(pace, fallback=True)
            if ledger is not None and ledger.get("day") != updated["day"]:
                with open(PACING_HISTORY_PATH, "a", opener=lambda path, flags: os.open(path, flags, 0o600)) as history:
                    history.write(json.dumps(ledger, sort_keys=True) + "\n")
            if updated != ledger:
                _write_0600(PACING_PATH, json.dumps(updated, indent=2, sort_keys=True) + "\n")
        return pace
    except Exception as exc:
        return Pace(frozenset(), 0.0, 0.0, now, now, problem=f"pacing could not run ({exc})")


def _clock(epoch: float, zone, today: str) -> str:
    moment = datetime.fromtimestamp(epoch, zone)
    hour = moment.hour % 12 or 12
    text = f"{hour}:{moment.minute:02d}{'am' if moment.hour < 12 else 'pm'} {moment.tzname()}"
    return text if moment.date().isoformat() == today else f"{moment.strftime('%a')} {text}"


def describe_pace(pace: Pace, patterns: list[str]) -> str:
    head = f"paced: {' '.join(patterns)}"
    if pace.problem is not None:
        return f"{head} — NOT PACING, {pace.problem}; routing as if unpaced"
    zone = pacing_zone()
    today, day_start, _ = local_day(time.time(), zone)
    draining = ", ".join(sorted(map(pool_name, pace.draining)))
    figures = f"today's budget {pace.budget:.1f} points, {pace.burned:.1f} burned"
    if pace.fallback:
        return (
            f"{head} — no other account can take a Claude session, so each takes work past its share"
            f" of today until one can ({figures})"
        )
    if pace.closed:
        return (
            f"{head} — each has used its share of today ({figures}); new work goes to"
            f" the other accounts until {_clock(pace.day_end, zone, today)}"
            + (f", but {draining} drains on to its reset" if draining else "")
        )
    counted = f", counted from {_clock(pace.since, zone, today)}" if pace.since > day_start else ""
    return (
        f"{head} — first, each while short of its share of today, paced to run out at its own reset;"
        + (f" draining {draining};" if draining else "")
        + f" {figures}, {pace.budget - pace.burned:.1f} left{counted}"
    )


def _pid_is_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def load_session_leases(now_ts: float | None = None) -> list[dict]:
    now_ts = time.time() if now_ts is None else now_ts
    try:
        payload = json.loads(LEASES_PATH.read_text())
    except (OSError, json.JSONDecodeError):
        return []
    leases = payload.get("leases") if isinstance(payload, dict) else None
    if not isinstance(leases, list):
        return []
    return [
        lease
        for lease in leases
        if isinstance(lease, dict)
        and isinstance(lease.get("pid"), int)
        and _pid_is_alive(lease["pid"])
        and now_ts - float(lease.get("updated_at", 0)) <= LEASE_STALE_S
    ]


def save_session_leases(leases: list[dict]) -> None:
    _write_0600(
        LEASES_PATH,
        json.dumps({"version": 1, "leases": leases}, indent=2, sort_keys=True) + "\n",
    )


def upsert_session_lease(
    pid: int,
    session_id: str | None,
    label: str,
    model_family: str,
) -> None:
    with locked():
        now_ts = time.time()
        leases = [
            lease
            for lease in load_session_leases(now_ts)
            if lease.get("pid") != pid
        ]
        leases.append(
            {
                "pid": pid,
                "session_id": session_id,
                "label": label,
                "model_family": model_family,
                "updated_at": now_ts,
            }
        )
        save_session_leases(leases)


def remove_session_lease(pid: int) -> None:
    with locked():
        leases = [
            lease
            for lease in load_session_leases()
            if lease.get("pid") != pid
        ]
        save_session_leases(leases)


SYNC_VAULT = "~/.accounts/vault.json"


def sync_hosts() -> tuple[str, ...]:
    """SSH targets to converge the vault with, first reachable one wins.
    Unset means vault sync is off."""
    raw = os.environ.get("ACCOUNTS_SYNC_HOSTS") or _conf_var("ACCOUNTS_SYNC_HOSTS")
    return tuple(raw.split())


def sync_host(timeout: int = 3) -> str | None:
    for host in sync_hosts():
        r = subprocess.run(
            ["ssh", "-o", "BatchMode=yes", "-o", f"ConnectTimeout={timeout}", host, "true"],
            capture_output=True,
        )
        if r.returncode == 0:
            return host
    return None


def merge_token_vaults(a: dict, b: dict) -> dict:
    """Union by label; the newer mint wins. Both sides keep the full set."""
    out: dict = {"version": 1, "tokens": {}}
    for src in (a, b):
        for label, entry in (src.get("tokens") or {}).items():
            cur = out["tokens"].get(label)
            if cur is None or entry.get("minted_at", 0) > cur.get("minted_at", 0):
                out["tokens"][label] = entry
    return out


def sync_with_remote(quiet: bool = False) -> bool:
    """Converge the token vault with the sync host: pull, merge (newest mint per
    label wins), write local, push the merged set back — both machines end up
    with the full vault. Best-effort: unreachable leaves local untouched.
    Tokens transit ssh stdio only, never argv."""
    if not sync_hosts():
        if not quiet:
            print("no ACCOUNTS_SYNC_HOSTS configured — vault stays local-only")
        return False
    host = sync_host()
    if host is None:
        if not quiet:
            print("sync host unreachable — vault stays local-only (run `accounts sync` later)")
        return False
    r = subprocess.run(
        ["ssh", "-o", "BatchMode=yes", host, f"cat {SYNC_VAULT} 2>/dev/null || true"],
        capture_output=True,
        text=True,
    )
    try:
        remote = json.loads(r.stdout) if r.stdout.strip() else {"version": 1, "tokens": {}}
    except json.JSONDecodeError:
        remote = {"version": 1, "tokens": {}}
    merged = merge_token_vaults(load_token_vault(), remote)
    save_token_vault(merged)
    push = subprocess.run(
        [
            "ssh",
            "-o",
            "BatchMode=yes",
            host,
            f"mkdir -p ~/.accounts && chmod 700 ~/.accounts && cat > {SYNC_VAULT} && chmod 600 {SYNC_VAULT}",
        ],
        input=json.dumps(merged, indent=2, sort_keys=True) + "\n",
        capture_output=True,
        text=True,
    )
    ok = push.returncode == 0
    if not quiet:
        if ok:
            print(f"synced with {host}: {len(merged['tokens'])} token(s) on both sides")
        else:
            print(f"pulled from {host} but push failed: {push.stderr.strip()[:120]}")
    return ok


def cmd_sync(_args) -> None:
    """Converge ~/.accounts/vault.json between this machine and the sync host."""
    sync_with_remote()


# ── moving an account between machines ────────────────────────────────────

# `accounts` is not on a non-interactive ssh login's PATH; the router shims are.
REMOTE_ACCOUNTS = 'PATH="$HOME/.accounts/bin:$HOME/.local/bin:$PATH" accounts'
# A copied login races the original over refresh-token rotation, so only move may export or import.
MOVE_ENV = "ACCOUNTS_MOVE"


def label_token(label: str, entry: dict) -> str:
    return f"{label}:{entry['email']}|{entry['org_uuid']}"


def export_payload(label: str) -> dict:
    with locked():
        blobs = load_blobs()
        sync_profile_credentials(blobs, persist=True)
    entry = (blobs.get("accounts") or {}).get(label)
    if not entry:
        raise AccountsError(f"'{label}' has no stored account")
    if not entry.get("email") or not entry.get("org_uuid"):
        raise AccountsError(f"'{label}' has no recorded identity")
    return {"label": label, "entry": entry, "label_line": label_token(label, entry)}


def _refuse_identity_collision(stored: dict, label: str, entry: dict) -> None:
    identity = (entry["email"], entry["org_uuid"])
    for other, existing in stored.items():
        same_identity = (existing.get("email"), existing.get("org_uuid")) == identity
        if other != label and same_identity:
            raise AccountsError(f"'{other}' already holds this account")
        if other == label and not same_identity:
            raise AccountsError(f"'{label}' already holds a different account")


def import_account(payload: dict) -> str:
    label = payload["label"]
    entry = payload["entry"]
    with locked():
        blobs = load_blobs()
        stored = blobs.setdefault("accounts", {})
        _refuse_identity_collision(stored, label, entry)
        # A Keychain item left from an earlier tenancy would shadow the new file.
        if not reset_profile_keychain(label):
            raise AccountsError(f"could not remove the '{label}' profile keychain item")
        stored[label] = entry
        save_blobs(blobs)
        set_conf_label_token(label, payload["label_line"])
        ensure_native_profile(label, entry)
        write_profile_credentials(label, entry["blob"])
        clear_profile_account_state(label)
    _repaint_board()
    return label


def register_account(label: str) -> dict:
    blob = profile_live_blob(label) or ""
    access_token = blob_access_token(blob)
    if not access_token:
        raise AccountsError(f"the '{label}' profile has no login")
    identity = identity_from_profile(fetch_profile(access_token) or {})
    if not identity["email"] or not identity["org_uuid"]:
        raise AccountsError(f"the '{label}' login did not resolve to an account")
    entry = {key: identity[key] for key in ("email", "org_uuid", "org_type", "plan")}
    set_entry_blob(entry, blob)
    with locked():
        blobs = load_blobs()
        stored = blobs.setdefault("accounts", {})
        _refuse_identity_collision(stored, label, entry)
        stored[label] = entry
        save_blobs(blobs)
        set_conf_label_token(label, label_token(label, entry))
        # No keychain reset, unlike import: on a Mac that item holds this very login.
        ensure_native_profile(label, entry)
    _repaint_board()
    return entry


def _refuse_if_pinned(label: str) -> None:
    if _load_global_mode_snapshot()[0].get("label") == label:
        raise AccountsError(f"'{label}' is the pinned account; `accounts auto` first")


def account_stored(label: str) -> bool:
    try:
        return label in (load_blobs().get("accounts") or {})
    except AccountsError:
        # An unreadable store is not a removal.
        return True


def _conf_label_token(label: str) -> str | None:
    return next(
        (token for token in _conf_var("ACCOUNT_LABELS").split() if token.startswith(f"{label}:")),
        None,
    )


def _wait_for_sessions_to_leave(label: str) -> bool:
    deadline = time.time() + FORGET_DRAIN_S
    while any(lease.get("label") == label for lease in load_session_leases()):
        if time.time() >= deadline:
            return False
        time.sleep(1)
    return True


def _restore_account(label: str, entry: dict | None, token: str | None) -> None:
    with locked():
        if entry is not None:
            blobs = load_blobs()
            blobs.setdefault("accounts", {})[label] = entry
            save_blobs(blobs)
        if token is not None:
            set_conf_label_token(label, token)


def _strip_profile_login(label: str) -> None:
    credentials = native_profile_path(label) / ".credentials.json"
    try:
        mcp_oauth = _mcp_oauth(credentials.read_text())
    except OSError:
        return
    if mcp_oauth:
        _write_0600(credentials, json.dumps({"mcpOAuth": mcp_oauth}))
    else:
        credentials.unlink()


def forget_account(label: str) -> None:
    with locked():
        _refuse_if_pinned(label)
        blobs = load_blobs()
        entry = (blobs.get("accounts") or {}).pop(label, None)
        token = _conf_label_token(label)
        save_blobs(blobs)
        set_conf_label_token(label, None)
    try:
        # Live supervisors see the entry gone and reroute their sessions first.
        if not _wait_for_sessions_to_leave(label):
            raise AccountsError(
                f"'{label}' still has a live session after {FORGET_DRAIN_S:.0f}s: its supervisor"
                " found no other account or predates removal rerouting; `accounts set` another account first"
            )
        with locked():
            if not reset_profile_keychain(label):
                raise AccountsError(f"could not remove the '{label}' profile keychain item")
            _strip_profile_login(label)
            clear_profile_account_state(label)
    except AccountsError:
        _restore_account(label, entry, token)
        raise
    _repaint_board()


def _repaint_board() -> None:
    try:
        poll_and_write_snapshot()
    except AccountsError as exc:
        # A running watcher repaints on its own next cycle.
        if "collector is already running" not in str(exc):
            raise


def _box_shell(host: str, command: str, payload: str | None = None):
    return subprocess.run(
        ["ssh", "-o", "BatchMode=yes", host, command],
        input=payload,
        capture_output=True,
        text=True,
    )


def _remote_accounts(host: str, command: str, payload: str | None = None, *, move: bool = False):
    prefix = f"{MOVE_ENV}=1 " if move else ""
    return _box_shell(host, f"{prefix}{REMOTE_ACCOUNTS} {command}", payload)


def _remote_error(host: str, step: str, result) -> AccountsError:
    return AccountsError(f"{host} {step} failed: {result.stderr.strip()[:200]}")


def move_to(label: str, host: str) -> None:
    _refuse_if_pinned(label)
    payload = json.dumps(export_payload(label))
    result = _remote_accounts(host, "import", payload, move=True)
    print(result.stdout, end="")
    if result.returncode != 0:
        raise _remote_error(host, "import", result)
    forget_account(label)
    print(f"forgot {label}")


def move_from(label: str, host: str) -> None:
    exported = _remote_accounts(host, f"export {shlex.quote(label)}", move=True)
    if exported.returncode != 0:
        raise _remote_error(host, "export", exported)
    try:
        payload = json.loads(exported.stdout)
    except json.JSONDecodeError as exc:
        raise AccountsError(f"{host} export did not return an account") from exc
    import_account(payload)
    print(f"imported {label}")
    forgotten = _remote_accounts(host, f"forget {shlex.quote(label)}")
    print(forgotten.stdout, end="")
    if forgotten.returncode != 0:
        raise _remote_error(host, "forget", forgotten)


def _refuse_outside_move() -> None:
    if os.environ.get(MOVE_ENV) != "1":
        die(
            "a login lives on one machine; `accounts move --to HOST LABEL` moves it, and a second"
            " machine logs in on its own: `accounts login --box HOST LABEL`"
        )


def cmd_export(args) -> None:
    """Write one account as JSON for `accounts import` on another machine."""
    _refuse_outside_move()
    if sys.stdout.isatty():
        die("export writes a credential; pipe it, never print it to a terminal")
    print(json.dumps(export_payload(args.label)))


def cmd_import(_args) -> None:
    """Install an account from `accounts export` JSON on stdin."""
    _refuse_outside_move()
    try:
        payload = json.loads(sys.stdin.read())
    except json.JSONDecodeError as exc:
        raise AccountsError("import expects the JSON `accounts export` writes") from exc
    print(f"imported {import_account(payload)}")


def cmd_forget(args) -> None:
    """Remove an account from this machine, keeping its profile directory."""
    forget_account(args.label)
    print(f"forgot {args.label}")


def cmd_move(args) -> None:
    """Move an account to or from another machine: import there, then forget here."""
    if args.to:
        move_to(args.label, args.to)
    else:
        move_from(args.label, args.from_host)


# ── logging a box in on its own ───────────────────────────────────────────

LOGIN_URL_RE = re.compile(r"https://\S*oauth/authorize\S*")
LOGIN_EXIT_RE = re.compile(r"accounts-login-exit: (\d+)")
LOGIN_URL_WAIT_S = 60.0
LOGIN_DONE_WAIT_S = 120.0
LOGIN_POLL_S = 1.0


def default_box() -> str:
    box = os.environ.get("ACCOUNTS_BOX") or _conf_var("ACCOUNTS_BOX") or next(iter(sync_hosts()), "")
    if not box:
        raise AccountsError("name the box: `accounts login --box HOST LABEL`, or set ACCOUNTS_BOX")
    return box


def login_session_name(label: str) -> str:
    # tmux rewrites "." in a session name, which would break every later -t.
    return "accounts-login-" + label.replace(".", "_")


def _login_launch_command(label: str) -> str:
    session = login_session_name(label)
    login = (
        'PATH="$HOME/.local/bin:$PATH" '
        f'CLAUDE_CONFIG_DIR="$HOME/.accounts/profiles/{label}" claude auth login --claudeai; '
        'echo "accounts-login-exit: $?"; sleep 600'
    )
    return f"tmux new-session -d -s {session} -x 400 -y 50 {shlex.quote(login)}"


def _wait_for_pane(host: str, session: str, pattern: re.Pattern, wait_s: float, what: str):
    deadline = time.monotonic() + wait_s
    while True:
        pane = _box_shell(host, f"tmux capture-pane -p -J -S -200 -t {session}")
        match = pattern.search(pane.stdout or "")
        if match:
            return match
        if time.monotonic() >= deadline:
            raise AccountsError(f"{host}: {what} did not appear within {wait_s:.0f}s")
        time.sleep(LOGIN_POLL_S)


def _run_box_login(label: str, host: str) -> None:
    session = login_session_name(label)
    started = _box_shell(host, _login_launch_command(label))
    if started.returncode != 0:
        raise _remote_error(host, "tmux start", started)
    url = _wait_for_pane(host, session, LOGIN_URL_RE, LOGIN_URL_WAIT_S, "the login URL").group(0)
    print(f"open this in a browser signed in to the account for {label}:\n\n  {url}\n")
    code = getpass.getpass("paste the code the browser shows: ").strip()
    if not code:
        raise AccountsError("no code entered")
    # The code goes over stdin into a tmux buffer, never into an argv on either machine.
    fed = _box_shell(
        host,
        f"tmux load-buffer -b {session} - && tmux paste-buffer -d -b {session} -t {session}"
        f" && tmux send-keys -t {session} Enter",
        code,
    )
    if fed.returncode != 0:
        raise _remote_error(host, "code entry", fed)
    done = _wait_for_pane(host, session, LOGIN_EXIT_RE, LOGIN_DONE_WAIT_S, "the login result")
    if done.group(1) != "0":
        raise AccountsError(f"{host}: claude auth login exited {done.group(1)}")


def login_box(label: str, host: str) -> None:
    native_profile_path(label)  # rejects a label that is unsafe in the box's shell
    if not sys.stdin.isatty():
        raise AccountsError("login --box needs a terminal: it asks for the code the browser shows")
    prepared = _remote_accounts(host, f"register --prepare {shlex.quote(label)}")
    if prepared.returncode != 0:
        raise _remote_error(host, "profile setup", prepared)
    session = login_session_name(label)
    _box_shell(host, f"tmux kill-session -t {session} 2>/dev/null; true")
    try:
        _run_box_login(label, host)
    finally:
        _box_shell(host, f"tmux kill-session -t {session} 2>/dev/null; true")
    registered = _remote_accounts(host, f"register {shlex.quote(label)}")
    print(registered.stdout, end="")
    if registered.returncode != 0:
        raise _remote_error(host, "register", registered)
    board = _remote_accounts(host, "ls")
    line = next((row for row in board.stdout.splitlines() if row.split()[:1] == [label]), None)
    print(line.strip() if line else f"{host} board has no row for {label} yet")


def cmd_login(args) -> None:
    """Log a box in to LABEL with its own /login, so no credential leaves either machine."""
    login_box(args.label, args.box or default_box())


def cmd_register(args) -> None:
    """Record the login in LABEL's profile as the account it resolves to."""
    if args.prepare:
        prepare_login_profile(args.label)
        return
    entry = register_account(args.label)
    print(f"registered {args.label}: {entry['email']}")


def cmd_mint(args) -> None:
    """Run `claude setup-token` and pipe the minted token straight into the
    vault — it is never displayed and never transits a transcript. The browser
    flow picks the account; the live keychain login is undisturbed."""
    label = args.label
    print(f"minting a long-lived token for '{label}' — approve in the browser...")
    r = subprocess.run(["claude", "setup-token"], stdout=subprocess.PIPE, text=True)
    m = TOKEN_RE.search(r.stdout or "")
    if r.returncode != 0 or not m:
        die("setup-token did not produce a token (browser flow cancelled?)")
    vault = load_token_vault()
    now = time.time()
    vault.setdefault("tokens", {})[label] = {
        "token": m.group(0),
        "minted_at": int(now),
        "expires_at": int(now + TOKEN_LIFETIME_S),
    }
    save_token_vault(vault)
    print(f"vaulted token for {label} (expires in ~1 year); it was not displayed")
    sync_with_remote(quiet=False)


def cmd_tokens(_args) -> None:
    vault = load_token_vault()
    tokens = vault.get("tokens") or {}
    if not tokens:
        print("no minted headless-job tokens")
        return
    now = time.time()
    for label in sorted(tokens):
        e = tokens[label]
        days = int((e.get("expires_at", 0) - now) / 86400)
        state = f"{days}d left" if days > 0 else "EXPIRED — re-mint"
        print(f"  {label:<12} minted {datetime.fromtimestamp(e.get('minted_at', 0)).date()}  {state}")


def _fable_first(rows: list[dict], order: list[str] | None = None) -> list[dict]:
    order = route_order() if order is None else order

    def key(r: dict) -> tuple:
        if fable_eligible(r["five_hour"], r["seven_day"], r["fable"]):
            return (0, route_group(r, order), *_fable_rank(r))
        return (1,)

    return sorted(rows, key=key)


def _route_preferences() -> tuple[dict, str | None, bool]:
    mode = load_mode()
    if mode.get("policy_scope") == "pane":
        return mode, mode.get("label"), True
    session_pin = (os.environ.get("ACCOUNTS_PIN") or None) if pins_enabled() else None
    if session_pin is not None:
        return mode, session_pin, False
    if mode.get("mode") == "set":
        return mode, mode.get("label"), True
    return mode, None, False


def confirm_stale_candidate(
    *,
    excludes: set[str],
    require_fable: bool,
) -> bool:
    """Resolve ONE stale row against the API. True when the board changed.

    Selection rejects a stale row because its old percentage strands sessions on
    spent accounts (see effective_pcts). When that leaves no candidate at all,
    the caller is stuck on an account it should be leaving, and one request
    turns the blocking unknown into a fact. Deliberately outside locked(): that
    flock blocks, so holding it across a request queues every other supervisor.
    """
    try:
        blobs = load_blobs()
        candidates = rank_profile_rows(
            [
                row
                for row in route_rows(blobs, None, time.time())
                if row.get("stale")
                and not row["expired"]
                and row["label"] not in excludes
            ],
            require_fable=require_fable,
        )
        if not candidates:
            return False
        CONFIRM_POLL_LOCK_PATH.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        fresh_lock = not CONFIRM_POLL_LOCK_PATH.exists()
        with open(CONFIRM_POLL_LOCK_PATH, "a+") as handle:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return False
            if not fresh_lock:
                age = time.time() - os.fstat(handle.fileno()).st_mtime
                if age < CONFIRM_POLL_COOLDOWN_S:
                    return False
            os.utime(CONFIRM_POLL_LOCK_PATH, None)
            label = candidates[0]["label"]
            entry = (blobs.get("accounts") or {}).get(label)
            if not entry:
                return False
            now = int(time.time())
            blob = profile_live_blob(label) or entry.get("blob", "")
            expiry = blob_access_expiry(blob)
            if expiry is not None and now >= expiry:
                refresh_dormant_profiles({label})
                blobs = load_blobs()
                entry = (blobs.get("accounts") or {}).get(label)
                if not entry:
                    return False
                now = int(time.time())
                blob = profile_live_blob(label) or entry.get("blob", "")
                expiry = blob_access_expiry(blob)
                if expiry is not None and now >= expiry:
                    return False
            token = blob_access_token(blob)
            if not token:
                return False
            email = entry.get("email")
            org_uuid = entry.get("org_uuid")
            if not email or not org_uuid:
                return False
            if blob != entry.get("blob", "") and not _token_matches_entry_identity(
                token,
                entry,
            ):
                return False
            usage = fetch_usage(token, timeout=CONFIRM_POLL_TIMEOUT_S)
            if usage is None:
                return False
            merge_reset_rows(
                {
                    f"{email}|{org_uuid}": usage_to_reset_row(email, org_uuid, usage, now)
                }
            )
            return True
    except Exception:
        return False


def any_authenticated_profile(
    *,
    avoid_labels: set[str] | None = None,
) -> dict | None:
    """The best-ranked profile whose credential still works, ignoring quota
    entirely. Quota decides which account to route to; it must not decide
    whether the app opens, because reading and resuming a session costs none."""
    blobs = load_blobs()
    accounts_map = blobs.get("accounts") or {}
    now = time.time()
    rows = route_rows(blobs, None, now)
    last = last_resort(rows)
    avoid = set(avoid_labels or ()) | excluded_labels() | (last.held_back if last else set())
    ranked = [row["label"] for row in rows if row["label"] not in avoid]
    for label in ranked:
        candidate = accounts_map.get(label)
        if candidate is None:
            continue
        if verify_entry_auth(label, candidate, now) not in ("ok", "ok_rotated"):
            continue
        return {
            "profile": str(ensure_native_profile(label, candidate)),
            "label": label,
            "email": candidate.get("email") or "",
            "org_uuid": candidate.get("org_uuid") or "",
        }
    return None


def select_profile(
    *,
    avoid_labels: set[str] | None = None,
    require_fable: bool = False,
    prefer_fable: bool | None = None,
    lease_pid: int | None = None,
    force_label: str | None = None,
    depart_from: str | None = None,
    margin_pct: float = 0.0,
    room_per_session: float = 0.0,
    to_last_resort: bool = True,
) -> dict | None:
    """Pick a routable profile, confirming a stale candidate if nothing else
    qualifies. The first pass is network-free; the retry only happens when
    staleness alone is what left no candidate. DEPART_FROM moves a session off
    that account to handoff_target's pick, made under the same lock as the
    lease, so sessions leaving a wall together each see the ones moved before.
    TO_LAST_RESORT=False keeps a session that needs no turn off an open last resort."""
    effective_avoid = set(avoid_labels or ())
    ignore_policy = False
    effective_force_label = force_label
    picked = _select_profile_once(
        avoid_labels=effective_avoid,
        require_fable=require_fable,
        prefer_fable=prefer_fable,
        lease_pid=lease_pid,
        force_label=effective_force_label,
        ignore_policy=ignore_policy,
        depart_from=depart_from,
        margin_pct=margin_pct,
        room_per_session=room_per_session,
        to_last_resort=to_last_resort,
    )
    if (
        picked is not None
        and hard_session_limit_enabled()
        and profile_session_limit_reached(picked["label"])
    ):
        effective_avoid.add(picked["label"])
        effective_force_label = None
        ignore_policy = True
        picked = _select_profile_once(
            avoid_labels=effective_avoid,
            require_fable=require_fable,
            prefer_fable=prefer_fable,
            lease_pid=lease_pid,
            force_label=effective_force_label,
            ignore_policy=ignore_policy,
            to_last_resort=to_last_resort,
        )
    if picked is not None or ((force_label is not None or depart_from is not None) and not ignore_policy):
        return picked
    if not confirm_stale_candidate(
        excludes=excluded_labels() | effective_avoid,
        require_fable=require_fable,
    ):
        return None
    return _select_profile_once(
        avoid_labels=effective_avoid,
        require_fable=require_fable,
        prefer_fable=prefer_fable,
        lease_pid=lease_pid,
        force_label=effective_force_label,
        ignore_policy=ignore_policy,
        to_last_resort=to_last_resort,
    )


def _select_profile_once(
    *,
    avoid_labels: set[str] | None = None,
    require_fable: bool = False,
    prefer_fable: bool | None = None,
    lease_pid: int | None = None,
    force_label: str | None = None,
    ignore_policy: bool = False,
    depart_from: str | None = None,
    margin_pct: float = 0.0,
    room_per_session: float = 0.0,
    to_last_resort: bool = True,
) -> dict | None:
    avoid_labels = avoid_labels or set()
    with locked():
        blobs = load_blobs()
        blocked_labels = sync_profile_credentials(blobs, persist=True)
        mode, pin, force_pin = _route_preferences()
        if ignore_policy:
            pin = None
            force_pin = False
        elif depart_from is not None:
            force_label = handoff_target(
                depart_from,
                require_fable=require_fable,
                margin_pct=margin_pct,
                room_per_session=room_per_session,
            )
            if force_label is None:
                return None
        if force_label is not None:
            pin = force_label
            force_pin = True
        board = route_rows(blobs, None, time.time())
        rows = [row for row in board if row["label"] not in blocked_labels]
        if prefer_fable is None:
            prefer_fable = require_fable or (
                not ignore_policy and mode.get("mode") == "fable"
            )
        leases = load_session_leases()
        order = route_order()
        pace = pacing_today(rows)
        sessions = lease_counts(leases, lease_pid)
        rows = rank_profile_rows(
            rows,
            require_fable=prefer_fable,
            order=order,
            pace=pace,
            sessions=sessions,
        )
        if prefer_fable and not require_fable:
            rows = _fable_first(rows, order)
        kept_off = excluded_labels() | avoid_labels | pacing_excludes(pace)
        accounts_map = blobs.get("accounts") or {}
        dirty = False
        while True:
            last = last_resort(board)
            excludes = kept_off
            if last is not None:
                excludes = kept_off | (last.held_back if to_last_resort else last.labels)
            picked = pick_profile_route(
                rows,
                excludes,
                pin,
                require_fable=require_fable,
                force_pin=force_pin,
                sessions=sessions,
            )
            if picked is None:
                break
            candidate = accounts_map.get(picked)
            if candidate is None:
                break
            verdict = verify_entry_auth(picked, candidate, time.time())
            if verdict in ("ok", "ok_rotated"):
                if verdict == "ok_rotated":
                    dirty = True
                if dirty:
                    save_blobs(blobs)
                profile = ensure_native_profile(picked, candidate)
                if lease_pid is not None:
                    existing = next(
                        (
                            lease
                            for lease in leases
                            if lease.get("pid") == lease_pid
                        ),
                        {},
                    )
                    upsert_session_lease(
                        lease_pid,
                        existing.get("session_id"),
                        picked,
                        existing.get("model_family")
                        or ("fable" if require_fable else "general"),
                    )
                return {
                    "profile": str(profile),
                    "label": picked,
                    "email": candidate.get("email") or "",
                    "org_uuid": candidate.get("org_uuid") or "",
                }
            if verdict == "dead":
                dirty = True
                board = [{**row, "expired": True} if row["label"] == picked else row for row in board]
            rows = [row for row in rows if row["label"] != picked]
        if dirty:
            save_blobs(blobs)
    return None


def _profile_row_eligible(
    row: dict | None,
    label: str,
    excludes: set[str],
    *,
    require_fable: bool,
) -> bool:
    return bool(
        row
        and not row["expired"]
        and not row.get("stale")
        and label not in excludes
        and (
            fable_eligible(
                row["five_hour"],
                row["seven_day"],
                row["fable"],
            )
            if require_fable
            else takes_general_work(row)
        )
    )


def profile_fable_exhausted(label: str) -> bool:
    try:
        rows = route_rows(load_blobs(), label, time.time())
        row = next((candidate for candidate in rows if candidate["label"] == label), None)
        return bool(
            row
            and not row.get("stale")
            and not fable_eligible(
                row["five_hour"],
                row["seven_day"],
                row["fable"],
            )
        )
    except Exception:
        return False


def profile_general_exhausted(label: str) -> bool:
    try:
        rows = route_rows(load_blobs(), label, time.time())
        row = next((candidate for candidate in rows if candidate["label"] == label), None)
        return bool(
            row
            and not row.get("stale")
            and not takes_general_work(row)
        )
    except Exception:
        return False


def _running_row(label: str) -> dict | None:
    """LABEL's row as a session running there reads it: a window past its reset is no wall however old
    the last poll, since the session's own 429 marks the next one."""
    rows = route_rows(load_blobs(), label, time.time(), float("inf"))
    return next((row for row in rows if row["label"] == label), None)


def profile_session_limit_reached(label: str) -> bool:
    try:
        row = _running_row(label)
        return bool(row and _at_hard_limit(row["five_hour"], row["seven_day"]))
    except Exception:
        return False


def profile_fable_limit_reached(label: str) -> bool:
    """The Fable window is spent; a Fable session kept here bills extra usage."""
    try:
        row = _running_row(label)
        return bool(row and _at_hard_limit(row["fable"]))
    except Exception:
        return False


def _at_hard_limit(*pcts: float | None) -> bool:
    return any(pct is not None and pct >= SESSION_HARD_LIMIT_PCT for pct in pcts)


def next_routable_at(*, require_fable: bool = False, now_ts: float | None = None) -> float | None:
    """The soonest moment the board could route again: the next window reset or
    detected-limit expiry on an account that is allowed to take work. Whether it
    then routes stays select_profile's call; this only says when to ask again.
    None when nothing on the board changes on its own."""
    now_ts = time.time() if now_ts is None else now_ts
    resets = load_resets()
    limits = load_session_limits(now_ts)
    excludes = excluded_labels()
    window_keys = ["five_hour_reset", "seven_day_reset"]
    if require_fable:
        window_keys.append("fable_reset")
    moments: list[float] = []
    for label, entry in (load_blobs().get("accounts") or {}).items():
        if label in excludes or entry_needs_login(entry, now_ts):
            continue
        row = resets_row(resets, entry.get("email"), entry.get("org_uuid"))
        moments += [
            reset.timestamp()
            for reset in (parse_iso(row.get(key)) for key in window_keys)
            if reset is not None
        ]
        key = f"{entry.get('email')}|{entry.get('org_uuid')}"
        marker_keys = [key, f"{key}|fable"] if require_fable else [key]
        moments += [
            float(limits[marker]["expires_at"])
            for marker in marker_keys
            if marker in limits
        ]
    pace = pacing_today(now=now_ts)
    # A paced account out for today takes work again at the next local midnight.
    if pacing_excludes(pace):
        moments.append(pace.day_end)
    ahead = [moment for moment in moments if moment > now_ts]
    return min(ahead) if ahead else None


def profile_near_wall(label: str) -> bool:
    """True when the active account is close enough to a rate wall to leave now.

    profile_general_exhausted fires at RATE_CAP_PCT, the same bar a target must
    clear, so it only ever reports a wall already hit. Staleness still gates:
    the statusline rewrites the active row every render, so an unknown row here
    means something is wrong and guessing is worse than staying.
    """
    try:
        row = _running_row(label)
        return bool(
            row
            and not row.get("stale")
            and departs(row)
        )
    except Exception:
        return False


def departs(row: dict) -> bool:
    """A session leaves at DEPART_PCT on either window, or at the wall for an account that runs to it."""
    cap = row.get("seven_day_cap", SEVEN_DAY_CAP_PCT)
    weekly_bar = DEPART_PCT if cap <= SEVEN_DAY_CAP_PCT else cap
    return any(
        pct is not None and pct >= bar for pct, bar in ((row["five_hour"], DEPART_PCT), (row["seven_day"], weekly_bar))
    )


def handoff_target(
    current_label: str,
    *,
    require_fable: bool,
    margin_pct: float = 0.0,
    room_per_session: float = 0.0,
) -> str | None:
    """Where a session on CURRENT_LABEL moves when it is not yet at a wall; None to stay. Never a
    last-resort account, which is for a session that has nowhere else to run. ROOM_PER_SESSION asks
    for that many points of room for each session the target would then hold."""
    try:
        blobs = load_blobs()
        mode, pin, force_pin = _route_preferences()
        order = route_order()
        rows = route_rows(blobs, current_label, time.time())
        pace = pacing_today(rows)
        sessions = lease_counts(load_session_leases())
        # The session asking holds one of its own account's leases; it is the one being placed.
        sessions[current_label] = max(0, sessions.get(current_label, 0) - 1)
        rows = rank_profile_rows(
            rows,
            require_fable=require_fable,
            order=order,
            pace=pace,
            sessions=sessions,
        )
        excludes = excluded_labels() | pacing_excludes(pace)
        last = last_resort(rows)
        if last is not None:
            excludes = excludes | last.labels
        current = next(
            (row for row in rows if row["label"] == current_label),
            None,
        )
        if room_per_session > 0.0:
            rows = [row for row in rows if crowding(row, sessions) * room_per_session <= 1.0]
        elif (
            require_fable
            and pin is None
            and _profile_row_eligible(
                current,
                current_label,
                excluded_labels(),
                require_fable=True,
            )
        ):
            if not departs(current):
                return None
            # Leaving a rate wall, not a fable ceiling: fable ranking ignores
            # the rate axes, so the move must buy rate runway to be worth it —
            # and the walled row often ranks first, so it must not pick itself.
            margin_pct = max(margin_pct, HANDOFF_MARGIN_PCT)
            excludes = excludes | {current_label}

        def buys_margin(target: str) -> bool:
            if margin_pct <= 0.0 or current is None:
                return True
            chosen = next((row for row in rows if row["label"] == target), None)
            if chosen is None:
                return False
            # Measured against each account's own ceiling, so one that runs to its wall counts its last 10%.
            return headroom(chosen) - headroom(current) >= margin_pct

        # The first group with an account that can take the session decides, unless that
        # account buys too little runway; then a later group gets its turn. Paced accounts
        # short of today's share, with room for the sessions they hold, come before every group.
        lead = {
            row["label"] for row in rows if pace is not None and not require_fable and leads_now(pace, row, sessions)
        }
        groups = [rows] if pin is not None else [
            [row for row in rows if row["label"] in lead],
            *(
                [row for row in rows if row["label"] not in lead and route_group(row, order) == group]
                for group in range(len(order) + 1)
            ),
        ]
        for group in groups:
            target = pick_profile_route(
                group,
                excludes,
                pin,
                require_fable=require_fable,
                force_pin=force_pin,
                sessions=sessions,
            )
            if target is None:
                continue
            if target == current_label:
                return None
            if buys_margin(target):
                return target
        return None
    except Exception:
        return None


def last_resort_return_due(label: str) -> bool:
    """Whether LABEL is a last-resort account and another account can take a session again."""
    try:
        if not is_last_resort(label):
            return False
        last = last_resort(route_rows(load_blobs(), label, time.time()))
        return last is not None and not last.others_out
    except Exception:
        return False


def rehome_wanted(label: str) -> bool:
    """Whether a session on LABEL whose prompt cache has gone cold should move: LABEL is excluded, its
    login or plan is dead, or it is paced and past its share of today. Another account opening up
    takes new sessions, never this one."""
    try:
        rows = route_rows(load_blobs(), label, time.time())
        dead = {row["label"] for row in rows if row["expired"]}
        return label in dead | excluded_labels() | pacing_excludes(pacing_today(rows))
    except Exception:
        return False


def cmd_pick_env(args) -> None:
    as_json = bool(getattr(args, "json", False))
    if not as_json:
        print("unset CLAUDE_CODE_OAUTH_TOKEN")
        print("unset CLAUDE_CONFIG_DIR")
        print("unset ACCOUNTS_ROUTED_LABEL")
        print("unset ACCOUNTS_ROUTED_EMAIL")
        print("unset ACCOUNTS_ROUTED_ORG_UUID")
    try:
        selected = select_profile(
            avoid_labels=set(getattr(args, "avoid", None) or []),
            require_fable=bool(getattr(args, "require_fable", False)),
            lease_pid=getattr(args, "lease_pid", None),
        )
    except Exception:
        selected = None
    if as_json:
        print(json.dumps(selected or {}, sort_keys=True))
        return
    if selected is None:
        return
    print(f"export CLAUDE_CONFIG_DIR={shlex.quote(selected['profile'])}")
    print(f"export ACCOUNTS_ROUTED_LABEL={shlex.quote(selected['label'])}")
    print(f"export ACCOUNTS_ROUTED_EMAIL={shlex.quote(selected['email'])}")
    print(f"export ACCOUNTS_ROUTED_ORG_UUID={shlex.quote(selected['org_uuid'])}")


# 5h is an imminent wall; 20% of a WEEK is still hours of runway, so the
# weekly axis gets a looser ceiling instead of blocking an otherwise-fresh
# account.
RATE_CAP_PCT = 80.0
# Five-hour and weekly points of room per live session below which a paced account stops leading.
SPILL_ROOM_PER_SESSION = 1.0
SEVEN_DAY_CAP_PCT = 90.0
# A lane goes back from a last-resort account only where it and every session already there would have
# this many points of room each: a fresh five-hour window takes 26, and one that is filling takes none,
# so a lane is not sent back to a wall it would leave again within minutes.
RETURN_ROOM_PER_SESSION = 3.0
# Above this on either axis an account is genuinely walled and never a
# last-resort pick.
HARD_WALL_PCT = 97.0
SESSION_HARD_LIMIT_PCT = 100.0
FABLE_CAP_PCT = 100.0
# Leave the active account here. Deliberately later than RATE_CAP_PCT, the bar a
# row must clear to RECEIVE work: moving a live session costs a stop and resume,
# so departure waits until the wall is imminent rather than merely approaching.
DEPART_PCT = 90.0
# A departure must buy this much runway. handoff_target ranks without a floor,
# so without a margin a 72.1% account hands off to a 72.0% one and re-fires.
HANDOFF_MARGIN_PCT = 15.0


def fable_eligible(
    _five_hour: float | None,
    _seven_day: float | None,
    fable: float | None,
) -> bool:
    return fable is not None and fable < FABLE_CAP_PCT


def _fable_rank(r: dict) -> tuple:
    return (
        float("inf") if r["fable"] is None else r["fable"],
        binding_pct(r["five_hour"], r["seven_day"]),
        float("inf") if r["five_hour"] is None else r["five_hour"],
        r["label"],
    )


def cmd_pane_set(args) -> None:
    _refuse_if_pins_off()
    if args.label not in declared_labels():
        raise AccountsError(f"'{args.label}' is not a declared account label")
    with locked():
        blobs = load_blobs()
        blocked_labels = sync_profile_credentials(blobs, persist=True)
        if args.label in blocked_labels:
            raise AccountsError(f"'{args.label}' has an unverified profile login")
        entry = (blobs.get("accounts") or {}).get(args.label)
        if not entry:
            raise AccountsError(f"'{args.label}' has no stored OAuth login")
        if entry_needs_login(entry, time.time()):
            raise AccountsError(f"'{args.label}' login is unusable — /login it first")
        ensure_native_profile(args.label, entry)
        save_pane_pin(args.label)
    print(f"PANE → {args.label}")


def cmd_pane_clear(_args) -> None:
    clear_pane_pin()
    print("PANE → global policy")


def cmd_brief(args) -> None:
    """Leave a session the first message and model of its next handoff relaunch."""
    try:
        session_id = str(uuid.UUID(args.session_id))
    except ValueError:
        raise AccountsError(f"'{args.session_id}' is not a session id")
    if "\n" in args.prompt:
        raise AccountsError("the brief prompt must be one line")
    _write_0600(
        HANDOFF_BRIEFS_PATH / f"{session_id}.json",
        json.dumps({"prompt": args.prompt, "model": args.model}) + "\n",
    )
    print(f"BRIEF → {session_id}")


def cmd_set(args) -> None:
    """Force supervised sessions onto <label>."""
    _refuse_if_pins_off()
    with locked():
        blobs = load_blobs()
        blocked_labels = sync_profile_credentials(blobs, persist=True)
        if args.label in blocked_labels:
            die(f"'{args.label}' has an unverified profile login")
        e = (blobs.get("accounts") or {}).get(args.label)
        if not e:
            die(f"'{args.label}' has no stored OAuth login")
        if entry_needs_login(e, time.time()):
            die(f"'{args.label}' login is unusable — /login it first")
        ensure_native_profile(args.label, e)
        save_mode("set", args.label)
    print(f"SET → {args.label}")
    print("supervised sessions use it until the routing mode changes")


def cmd_auto(_args) -> None:
    """Route each new session to the freshest account; running ones stay where they are."""
    blobs = load_blobs()
    blocked_labels = sync_profile_credentials(blobs, persist=False)
    board = route_rows(blobs, None, time.time())
    last = last_resort(board)
    rows = [row for row in board if row["label"] not in blocked_labels]
    pace = pacing_today(rows)
    sessions = lease_counts(load_session_leases())
    pick = pick_profile_route(
        rank_profile_rows(rows, pace=pace, sessions=sessions),
        excluded_labels() | pacing_excludes(pace) | (last.held_back if last else set()),
        None,
        sessions=sessions,
    )
    save_mode("auto", None)
    print("AUTO — new sessions use the freshest safe account; running ones stay until theirs cannot carry them")
    print(f"  next: {pick or '(none free)'}")


def cmd_fable(_args) -> None:
    """Run supervised sessions on Fable while Fable headroom is available."""
    blobs = load_blobs()
    blocked_labels = sync_profile_credentials(blobs, persist=False)
    board = route_rows(blobs, None, time.time())
    last = last_resort(board)
    rows = [row for row in board if row["label"] not in blocked_labels]
    pace = pacing_today(rows)
    excludes = excluded_labels() | pacing_excludes(pace) | (last.held_back if last else set())
    order = route_order()
    rows = in_route_order(rows, order)
    sessions = lease_counts(load_session_leases())
    if pace is not None:
        rows = paced_first(rows, pace, sessions)
    usable = sorted(
        (
            r
            for r in rows
            if r["label"] not in excludes
            and not r["expired"]
            and fable_eligible(r["five_hour"], r["seven_day"], r["fable"])
        ),
        key=lambda r: (route_group(r, order), *_fable_rank(r)),
    )
    save_mode("fable", None)
    print("FABLE — supervised sessions switch to Fable when headroom is available")
    if not usable:
        print(
            "  no Fable headroom anywhere right now — "
            f"routing normally (next {pick_profile_route(rows, excludes, None, sessions=sessions) or '(none free)'})"
        )
    else:
        best = usable[0]
        b = binding_pct(best["five_hour"], best["seven_day"], best["fable"])
        print(f"  next: {best['label']} (fable {best['fable']:.0f}%, binding {b:.0f}%)")


def board_zone():
    """The zone the statusline renders in: STATUSLINE_TZ, ~/.claude/statusline-tz, TZ, else local."""
    name = os.environ.get("STATUSLINE_TZ", "").strip()
    tz_file = HOME / ".claude" / "statusline-tz"
    if not name and tz_file.exists():
        name = "".join(tz_file.read_text().split())
    name = name or os.environ.get("TZ", "").strip()
    if name:
        try:
            return ZoneInfo(name)
        except (ZoneInfoNotFoundError, ValueError):
            raise AccountsError(f"unknown time zone: {name!r}")
    return datetime.now().astimezone().tzinfo


def _day_numbers() -> dict[str, int]:
    names: dict[str, int] = {}
    for index in range(7):
        names[calendar.day_abbr[index].lower()] = index + 1
        names[calendar.day_name[index].lower()] = index + 1
    return names


def parse_schedule_days(text: str) -> list[int]:
    """ISO weekdays (Monday 1) from `sat,sun` or `mon-fri`; a range may wrap past the week's end."""
    names = _day_numbers()
    days: set[int] = set()
    for part in text.lower().split(","):
        first, dash, last = part.strip().partition("-")
        if first not in names or (dash and last not in names):
            raise AccountsError(f"unknown day in {part.strip()!r}; use names like {calendar.day_abbr[0].lower()}")
        day, end = names[first], names[last] if dash else names[first]
        days.add(day)
        while day != end:
            day = day % 7 + 1
            days.add(day)
    return sorted(days)


def parse_schedule_hours(text: str) -> tuple[int, int]:
    """Minutes since midnight for `HH:MM-HH:MM`; the end may be 24:00 and must follow the start."""
    match = re.fullmatch(r"(\d{1,2}):(\d{2})-(\d{1,2}):(\d{2})", text.strip())
    if not match:
        raise AccountsError(f"hours must look like 20:00-24:00, not {text!r}")
    start_h, start_m, end_h, end_m = map(int, match.groups())
    start, end = start_h * 60 + start_m, end_h * 60 + end_m
    if start_m > 59 or end_m > 59 or end > 24 * 60 or start >= end:
        raise AccountsError(f"{text!r} is not a window within one day; split one that crosses midnight")
    return start, end


def load_board_schedule() -> list[dict]:
    try:
        record = json.loads(BOARD_SCHEDULE_PATH.read_text())
    except FileNotFoundError:
        return []
    except (OSError, json.JSONDecodeError) as error:
        raise AccountsError(f"{BOARD_SCHEDULE_PATH} is unreadable: {error}")
    return list(record.get("windows") or [])


def save_board_schedule(windows: list[dict]) -> None:
    if not windows:
        BOARD_SCHEDULE_PATH.unlink(missing_ok=True)
        return
    _write_0600(BOARD_SCHEDULE_PATH, json.dumps({"version": 1, "windows": windows}, indent=2) + "\n")


def active_board_window(windows: list[dict], now: datetime) -> int | None:
    """Index of the first window that holds `now` (already in the board's zone), or None."""
    minute = now.hour * 60 + now.minute
    for index, window in enumerate(windows):
        if now.isoweekday() in window["days"] and window["start"] <= minute < window["end"]:
            return index
    return None


def describe_board_window(window: dict) -> str:
    days = " ".join(calendar.day_abbr[day - 1] for day in window["days"])
    hours = f"{window['start'] // 60:02d}:{window['start'] % 60:02d}-{window['end'] // 60:02d}:{window['end'] % 60:02d}"
    shown = "every local account" if window["show"] == "all" else "only " + ", ".join(window["show"])
    return f"{days}  {hours}  {shown}"


def cmd_schedule(args) -> None:
    """View, add, remove or clear the windows that decide which local accounts the board shows."""
    windows = load_board_schedule()
    action = args.schedule_command
    if action == "add":
        start, end = parse_schedule_hours(args.hours) if args.hours else (0, 24 * 60)
        show: str | list[str] = "all"
        if args.show != "all":
            show = [label.strip() for label in args.show.split(",") if label.strip()]
            known = set((load_blobs().get("accounts") or {}).keys())
            unknown = [label for label in show if label not in known]
            if unknown:
                raise AccountsError(f"no stored account named {', '.join(unknown)}")
        windows.append({"days": parse_schedule_days(args.days), "start": start, "end": end, "show": show})
        save_board_schedule(windows)
    elif action == "remove":
        if not 1 <= args.number <= len(windows):
            raise AccountsError(f"there is no window {args.number}; `accounts schedule` lists them")
        windows.pop(args.number - 1)
        save_board_schedule(windows)
    elif action == "clear":
        windows = []
        save_board_schedule(windows)

    if not windows:
        print("no board schedule: the board follows ACCOUNTS_HIDE_OTHERS and ACCOUNTS_HIDE")
        return
    print("board schedule (first matching window wins):")
    for number, window in enumerate(windows, 1):
        print(f"  {number}. {describe_board_window(window)}")
    now = datetime.now(board_zone())
    active = active_board_window(windows, now)
    shown = (
        f"window {active + 1}, {describe_board_window(windows[active]).split('  ')[-1]}"
        if active is not None
        else "no window, so ACCOUNTS_HIDE_OTHERS and ACCOUNTS_HIDE apply"
    )
    print(f"now {now.strftime('%a %H:%M %Z')}: {shown}")


def _status_board() -> tuple[list[dict], Pace | None, list[str], LastResort | None]:
    """The board `accounts status` reads, in route order with the paced accounts that lead in
    front; today's pace; the route order; and the last-resort accounts' state."""
    with locked():
        blobs = load_blobs()
        capture_live_to_blobs(blobs)
        blocked_labels = sync_profile_credentials(blobs, persist=True)
    order = route_order()
    board = route_rows(blobs, None, time.time())
    rows = in_route_order([row for row in board if row["label"] not in blocked_labels], order)
    pace = pacing_today(rows)
    if pace is not None:
        rows = paced_first(rows, pace, lease_counts(load_session_leases()))
    return rows, pace, order, last_resort(board)


def _next_routes(
    rows: list[dict], pace: Pace | None, order: list[str], last: LastResort | None
) -> tuple[str, str | None, str | None]:
    """The routing mode as status names it, and the accounts it gives general and Fable work next."""
    mode = load_mode()
    sessions = lease_counts(load_session_leases())
    excludes = excluded_labels() | pacing_excludes(pace) | (last.held_back if last else set())
    ordered = rows
    pin = None
    force_pin = False
    if mode["mode"] == "set":
        scope = "PANE" if mode.get("policy_scope") == "pane" else "SET"
        tag = f"{scope} → {mode['label']}"
        pin = mode["label"]
        force_pin = True
    elif mode["mode"] == "fable":
        tag = "FABLE"
        ordered = _fable_first(rows, order)
    else:
        tag = "AUTO"
    general = pick_profile_route(ordered, excludes, pin, force_pin=force_pin, sessions=sessions)
    fable = pick_profile_route(ordered, excludes, pin, require_fable=True, force_pin=force_pin)
    return tag, general, fable


def pool_flag(key: str, pace: Pace | None) -> str:
    """How status marks a member of today's pool: taking work, or out for the day."""
    if pace is None or pace.problem is not None or key not in pace.labels:
        return ""
    if key in pace.to_wall:
        return "  [paced, runs to its wall]"
    if key in pace.draining:
        return "  [paced, draining]"
    if pace.takes(key) and not pace.short(key):
        return "  [paced, past today's share]"
    burned, share, _ = pace.standing.get(key, (0.0, 0.0, 0.0))
    if not pace.short(key) and burned < share:
        return "  [paced, ahead of today's pace]"
    if not pace.short(key):
        return "  [paced, out for today]"
    return "  [paced]"


def cmd_status(_args) -> None:
    rows, pace, order, last = _status_board()
    tag, next_general, next_fable = _next_routes(rows, pace, order, last)
    print(
        f"mode: {tag}   prefer: {lead_preference()}   general: {next_general or '(none free)'}"
        f"   fable: {next_fable or '(none free)'}"
    )
    print(f"order: {describe_route_order(order)}")
    if named_to_wall():
        print(f"to wall: {' '.join(named_to_wall())} — take work to 100% of the week; other unpaced accounts stop at 90%")
    if last is not None:
        print(describe_last_resort(last))
    codex_rows = []
    if pace is not None:
        print(describe_pace(pace, paced_patterns()))
        codex_rows = codex_paced_rows(paced_patterns(), time.time())
    width = max([12, *(len(pool_name(row["label"])) for row in codex_rows)])
    excludes = excluded_labels()
    for r in rows:
        if not r.get("five_hour_limited", True):
            pct = "none"
        else:
            pct = "—" if r["five_hour"] is None else f"{r['five_hour']:.0f}%"
        spct = "—" if r["seven_day"] is None else f"{r['seven_day']:.0f}%"
        fpct = "—" if r["fable"] is None else f"{r['fable']:.0f}%"
        flag = pool_flag(r["label"], pace)
        if r.get("canceled"):
            flag = "  ⚠canceled"
        elif r["expired"]:
            flag = "  ⚠login"
        elif not flag and r["label"] in excludes:
            flag = "  [excluded]"
        print(f"   {r['label']:<{width}} 5h {pct:>5}  7d {spct:>5}  fable {fpct:>5}{flag}")
    # Codex has no 5-hour or Fable window here, as on the board.
    for r in codex_rows:
        spct = "—" if r["seven_day"] is None else f"{r['seven_day']:.0f}%"
        flag = pool_flag(r["label"], pace)
        print(f"   {pool_name(r['label']):<{width}} 5h {'—':>5}  7d {spct:>5}  fable {'—':>5}{flag}")


def _short_of_walls(row: dict) -> bool:
    # The bar the lane launcher read off status before lead existed; an unknown reading passed it.
    return all(pct is None or pct < 100 for pct in (row["five_hour"], row["seven_day"]))


def _claude_lead(
    rows: list[dict], pace: Pace | None, order: list[str], last: LastResort | None
) -> str | None:
    """The general route if it has room: the board already puts the paced accounts that can take
    work first and leaves out the ones paced out."""
    _, general, _ = _next_routes(rows, pace, order, last)
    row = next((row for row in rows if row["label"] == general), None)
    if row is not None and _short_of_walls(row):
        return f"claude {general}"
    return None


def _codex_lead(codex_rows: list[dict], pace: Pace | None) -> str | None:
    """The paced Codex account first in line, else a Codex account with room that is not paced out."""
    lead = paced_lead([], codex_rows, pace)
    if lead is not None:
        return lead
    codex = codex_accounts.pick_account(
        codex_accounts.load_registry(),
        codex_accounts.load_usage(),
        codex_accounts.load_mode(),
        avoid=paced_out_codex(pace),
    )
    return None if codex is None else f"codex {codex}"


def new_work_lead(rows: list[dict], pace: Pace | None, order: list[str], last: LastResort | None) -> str:
    """Where new work on this machine goes now. auto: the paced lead while the pool has budget,
    else Claude, else Codex. codex or claude: that kind first, the other only when it has no
    account that can take the work."""
    codex_rows = [] if pace is None else codex_paced_rows(paced_patterns(), time.time())
    preference = lead_preference()
    if preference == "codex":
        lead = _codex_lead(codex_rows, pace) or _claude_lead(rows, pace, order, last)
    elif preference == "claude":
        lead = _claude_lead(rows, pace, order, last) or _codex_lead(codex_rows, pace)
    else:
        lead = paced_lead(rows, codex_rows, pace) or _claude_lead(rows, pace, order, last) or _codex_lead(codex_rows, pace)
    return lead or "none"


def cmd_lead(_args) -> None:
    print(new_work_lead(*_status_board()))


def cmd_prefer(args) -> None:
    if args.kind is not None:
        set_conf_var("ACCOUNTS_PREFER", args.kind)
    print(f"prefer: {lead_preference()}")


def _fmt_pct(value: float | None, stale: bool) -> str:
    if value is None:
        return "—"
    return f"{value:.0f}%{'~' if stale else ''}"


def cmd_ls(_args) -> None:
    blobs = load_blobs()
    blocked_labels = sync_profile_credentials(blobs, persist=False)
    rows = route_rows(blobs, None, time.time())
    if not rows:
        print("no stored accounts — /login in Claude Code once; the next accounts command captures it")
        return
    # stable sort: pushes dead creds last, keeps route_rows' binding order otherwise
    rows = sorted(rows, key=lambda r: r["expired"])
    excludes = excluded_labels()
    print(f"{'':2}{'label':<12} {'email':<32} {'5h':>6} {'7d':>6} {'fable':>6}")
    any_expired = False
    for r in rows:
        if r.get("canceled"):
            suffix = "  CANCELED — plan has no Claude Code access"
        elif r["expired"]:
            suffix = "  EXPIRED — /login to refresh"
            any_expired = True
        elif r["label"] in blocked_labels:
            suffix = "  [unverified]"
        elif r["label"] in excludes:
            suffix = "  [excluded]"
        else:
            suffix = ""
        print(
            f"  {r['label']:<12} {r['email'] or '?':<32} "
            f"{_fmt_pct(r['five_hour'], r['stale']) if r['five_hour_limited'] else 'none':>6} "
            f"{_fmt_pct(r['seven_day'], r['stale']):>6} "
            f"{_fmt_pct(r['fable'], r['stale']):>6}{suffix}"
        )
    print("\n~ = estimate stale (>3h since that account was polled)")
    print("pcts are USED (0% = full headroom), reset-aware; sorted best-first")
    if any_expired:
        print("EXPIRED = stored refresh token dead; switch to it needs a fresh /login")


def positive_interval(value: str) -> float:
    try:
        interval = float(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("interval must be a number greater than zero") from exc
    if not math.isfinite(interval) or interval < MIN_WATCH_INTERVAL:
        raise argparse.ArgumentTypeError(
            f"interval must be at least {MIN_WATCH_INTERVAL:g} seconds"
        )
    return interval


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="accounts", description=__doc__.split("\n\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)

    p_set = sub.add_parser(
        "set",
        help="force every supervised session onto <label>",
    )
    p_set.add_argument("label")
    p_set.set_defaults(fn=cmd_set)

    p_brief = sub.add_parser(
        "brief",
        help="set the first message (and model) a session relaunches with on its next handoff",
    )
    p_brief.add_argument("session_id")
    p_brief.add_argument("--prompt", required=True)
    p_brief.add_argument("--model")
    p_brief.set_defaults(fn=cmd_brief)

    p_pane = sub.add_parser("pane", help="set or clear this terminal pane's account policy")
    pane_sub = p_pane.add_subparsers(dest="pane_command", required=True)
    p_pane_set = pane_sub.add_parser("set", help="pin this terminal pane to a declared label")
    p_pane_set.add_argument("label")
    p_pane_set.set_defaults(fn=cmd_pane_set)
    pane_sub.add_parser("clear", help="return this pane to the global policy").set_defaults(
        fn=cmd_pane_clear
    )

    sub.add_parser(
        "auto",
        help="route each new session to the freshest account; running ones stay",
    ).set_defaults(fn=cmd_auto)
    sub.add_parser(
        "fable", help="run supervised sessions on Fable when headroom is available"
    ).set_defaults(fn=cmd_fable)
    sub.add_parser(
        "status",
        help="mode + per-account 5h/7d/fable headroom + ⚠login flags",
    ).set_defaults(fn=cmd_status)
    sub.add_parser(
        "lead",
        help="where new work on this machine goes now: claude <label>, codex <label> or none",
    ).set_defaults(fn=cmd_lead)
    p_prefer = sub.add_parser(
        "prefer",
        help="which kind of account new work tries first: codex, claude or auto; bare prints it",
    )
    p_prefer.add_argument("kind", nargs="?", choices=LEAD_PREFERENCES)
    p_prefer.set_defaults(fn=cmd_prefer)

    p_schedule = sub.add_parser(
        "schedule", help="view or change when the board shows which local accounts"
    )
    p_schedule.set_defaults(fn=cmd_schedule, schedule_command=None)
    schedule_sub = p_schedule.add_subparsers(dest="schedule_command")
    p_schedule_add = schedule_sub.add_parser(
        "add", help="add a window: days, optional HH:MM-HH:MM hours, and the accounts it shows"
    )
    p_schedule_add.add_argument("days", help="day names or ranges, e.g. sat,sun or mon-fri")
    p_schedule_add.add_argument("hours", nargs="?", help="HH:MM-HH:MM local time; all day when omitted")
    p_schedule_add.add_argument(
        "--show", default="all", help="'all' (default) or comma-separated account labels"
    )
    p_schedule_remove = schedule_sub.add_parser("remove", help="remove window N")
    p_schedule_remove.add_argument("number", type=int)
    schedule_sub.add_parser("clear", help="remove every window")

    sub.add_parser(
        "poll", help="refresh the usage board for all stored accounts now"
    ).set_defaults(fn=cmd_poll)

    p_watch = sub.add_parser("watch", help="poll all accounts in this foreground process")
    p_watch.add_argument("--interval", type=positive_interval, default=60.0)
    p_watch.set_defaults(fn=cmd_watch)

    p_mint = sub.add_parser("mint", help="mint + vault a 1-year token via claude setup-token")
    p_mint.add_argument("label", help="account label (from ACCOUNT_LABELS)")
    p_mint.set_defaults(fn=cmd_mint)

    sub.add_parser("tokens", help="list minted tokens and expiry").set_defaults(fn=cmd_tokens)

    p_refresh = sub.add_parser(
        "refresh", help="re-auth stale blobs via their refresh token (no browser)"
    )
    p_refresh.add_argument(
        "label", nargs="?", help="account to refresh (default: all stale-but-refreshable)"
    )
    p_refresh.set_defaults(fn=cmd_refresh)

    sub.add_parser("sync", help="converge the token vault with the sync host").set_defaults(fn=cmd_sync)

    p_move = sub.add_parser("move", help="move an account to or from another machine")
    p_move.add_argument("label")
    direction = p_move.add_mutually_exclusive_group(required=True)
    direction.add_argument("--to", metavar="HOST")
    direction.add_argument("--from", dest="from_host", metavar="HOST")
    p_move.set_defaults(fn=cmd_move)

    p_login = sub.add_parser(
        "login",
        help="log a box in to an account with its own /login; a login is never copied",
        description=(
            "Run a fresh Claude login inside the box's profile for LABEL and register it there."
            " The browser step happens here; no credential leaves either machine. A copied login"
            " races the original over refresh-token rotation and signs one machine out, so"
            " export and import refuse to run outside `accounts move`."
        ),
    )
    p_login.add_argument(
        "--box",
        required=True,
        nargs="?",
        const="",
        metavar="HOST",
        help="ssh host of the box (bare --box: ACCOUNTS_BOX, else the first sync host)",
    )
    p_login.add_argument("label")
    p_login.set_defaults(fn=cmd_login)

    p_register = sub.add_parser(
        "register", help="record the login in LABEL's profile as the account it resolves to"
    )
    p_register.add_argument("label")
    p_register.add_argument(
        "--prepare", action="store_true", help="only create the profile a login will land in"
    )
    p_register.set_defaults(fn=cmd_register)

    p_export = sub.add_parser(
        "export", help="write one account as JSON to a pipe (only under `accounts move`)"
    )
    p_export.add_argument("label")
    p_export.set_defaults(fn=cmd_export)

    sub.add_parser(
        "import", help="install an account from export JSON on stdin (only under `accounts move`)"
    ).set_defaults(fn=cmd_import)

    p_forget = sub.add_parser("forget", help="remove an account from this machine")
    p_forget.add_argument("label")
    p_forget.set_defaults(fn=cmd_forget)

    p_pick_env = sub.add_parser(
        "pick-env", help="emit env exports for the best routable account"
    )
    p_pick_env.add_argument("--json", action="store_true", help=argparse.SUPPRESS)
    p_pick_env.add_argument("--avoid", action="append", default=[], help=argparse.SUPPRESS)
    p_pick_env.add_argument("--require-fable", action="store_true", help=argparse.SUPPRESS)
    p_pick_env.add_argument("--lease-pid", type=int, help=argparse.SUPPRESS)
    p_pick_env.set_defaults(fn=cmd_pick_env)

    sub.add_parser("ls", help="list stored accounts with headroom").set_defaults(fn=cmd_ls)
    return parser


def main(argv: list[str] | None = None) -> None:
    retire_legacy_route_agent()
    parser = build_parser()

    args = parser.parse_args(argv)
    try:
        args.fn(args)
    except AccountsError as exc:
        die(str(exc))


if __name__ == "__main__":
    main()
