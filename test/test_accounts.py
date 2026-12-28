"""Unit tests for bin/accounts.py — pure logic only (no keychain, no network)."""

import collections
import dataclasses
import hashlib
import io
import json
import os
import pwd
import re
import subprocess
import sys
import threading
import time
import types
from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "bin"))

import accounts  # noqa: E402
import codex_accounts  # noqa: E402

NOW = datetime(2026, 7, 16, 20, 0, 0, tzinfo=timezone.utc)

# What the API returns for an account that turned out to be idle after all.
USAGE_OK = {
    "five_hour": {"utilization": 0, "resets_at": "2026-08-12T00:00:00Z"},
    "seven_day": {"utilization": 5, "resets_at": "2026-08-18T00:00:00Z"},
    "limits": [],
}

PAIRS = [
    ("acme-max", "jane.doe@acme.ai", "e1c8"),
    ("acme-work", "jane.doe@acme.ai", "52ae"),
    ("work", "*@acme.ai", None),
    ("gmail", "someone@gmail.com", None),
]


def test_the_suite_never_touches_the_real_home():
    assert accounts.HOME != Path(pwd.getpwuid(os.getuid()).pw_dir)


class TestResolveLabel:
    def test_uuid_qualified_beats_bare(self):
        assert accounts.resolve_label("jane.doe@acme.ai", "52ae", PAIRS) == "acme-work"

    def test_uuid_qualified_exact(self):
        assert accounts.resolve_label("jane.doe@acme.ai", "e1c8", PAIRS) == "acme-max"

    def test_bare_fallback_when_uuid_unknown(self):
        assert accounts.resolve_label("jane.doe@acme.ai", "zzzz", PAIRS) == "work"

    def test_bare_glob(self):
        assert accounts.resolve_label("other@acme.ai", None, PAIRS) == "work"

    def test_no_match_falls_back_to_localpart(self):
        assert accounts.resolve_label("x@nowhere.io", None, PAIRS) == "x"

    def test_no_email(self):
        assert accounts.resolve_label(None, None, PAIRS) == "?"


class TestKeychain:
    def test_read_handles_missing_security_binary(self, monkeypatch):
        def missing_binary(*_args, **_kwargs):
            raise FileNotFoundError

        monkeypatch.setattr(accounts.subprocess, "run", missing_binary)

        assert accounts.kc_read("profile-credential") is None


class TestEffectivePcts:
    def test_future_reset_keeps_pct(self):
        row = {
            "five_hour_pct": 55.0,
            "five_hour_reset": (NOW + timedelta(hours=2)).isoformat(),
        }
        assert accounts.effective_pcts(row, NOW)["five_hour"] == 55.0

    def test_missing_pct_is_none(self):
        assert accounts.effective_pcts({}, NOW)["five_hour"] is None

    def test_missing_reset_keeps_pct(self):
        row = {"seven_day_pct": 31.0}
        assert accounts.effective_pcts(row, NOW)["seven_day"] == 31.0


    def test_stale_passed_reset_does_not_show_false_headroom(self):
        # Access token lapsed → poller skipped this row → its reset slid into
        # the past WITHOUT a re-poll (last_seen older than the reset). The
        # window is NOT confirmed empty; effective must return the last-known
        # pct, not 0, or it strands a switch onto a spent account.
        now = datetime(2026, 7, 20, 18, 5, 1, tzinfo=timezone.utc)
        reset_past = datetime(2026, 7, 20, 18, 0, tzinfo=timezone.utc)
        polled_before_reset = datetime(2026, 7, 20, 17, 30, tzinfo=timezone.utc).timestamp()
        row = {
            "fable_pct": 100.0,
            "fable_reset": reset_past.isoformat(),
            "last_seen": polled_before_reset,
        }
        assert accounts.effective_pcts(row, now)["fable"] == 100.0

    @pytest.mark.parametrize("window", ["seven_day", "fable"])
    def test_a_weekly_window_reads_empty_for_five_minutes_with_no_poll(self, window):
        reset = datetime(2026, 7, 20, 18, 0, tzinfo=timezone.utc)
        row = {f"{window}_pct": 100.0, f"{window}_reset": reset.isoformat(), "last_seen": reset.timestamp() - 60}

        assert accounts.effective_pcts(row, reset + timedelta(seconds=299))[window] == 0.0

    def test_confirmed_reset_shows_empty(self):
        # Polled AFTER the reset (last_seen newer) → the window really rolled
        # over → 0 is correct.
        now = datetime(2026, 7, 20, 19, 0, tzinfo=timezone.utc)
        reset_past = datetime(2026, 7, 20, 18, 0, tzinfo=timezone.utc)
        polled_after_reset = datetime(2026, 7, 20, 18, 30, tzinfo=timezone.utc).timestamp()
        row = {
            "fable_pct": 100.0,
            "fable_reset": reset_past.isoformat(),
            "last_seen": polled_after_reset,
        }
        assert accounts.effective_pcts(row, now)["fable"] == 0.0


def test_hard_session_limit_is_on_unless_disabled(tmp_path, monkeypatch):
    config = tmp_path / "statusline.conf"
    monkeypatch.setattr(accounts, "CONF_PATH", config)
    monkeypatch.delenv("ACCOUNTS_HARD_SESSION_LIMIT", raising=False)

    assert accounts.hard_session_limit_enabled() is True

    config.write_text("ACCOUNTS_HARD_SESSION_LIMIT=0\n")

    assert accounts.hard_session_limit_enabled() is False

    monkeypatch.setenv("ACCOUNTS_HARD_SESSION_LIMIT", "1")

    assert accounts.hard_session_limit_enabled() is True

    monkeypatch.setenv("ACCOUNTS_HARD_SESSION_LIMIT", "0")

    assert accounts.hard_session_limit_enabled() is False


def test_the_handoff_notice_is_on_unless_disabled(tmp_path, monkeypatch):
    monkeypatch.setattr(accounts, "CONF_PATH", tmp_path / "statusline.conf")
    monkeypatch.delenv("ACCOUNTS_HANDOFF_NOTICE", raising=False)

    assert accounts.handoff_notice_enabled() is True


def test_a_brief_is_written_for_the_router_to_read(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(accounts, "HANDOFF_BRIEFS_PATH", tmp_path)
    sid = "cff03c01-c3ba-44dd-9849-c474ebad0143"

    accounts.main(["brief", sid, "--prompt", "resume the loop", "--model", "fable"])

    assert json.loads((tmp_path / f"{sid}.json").read_text()) == {"prompt": "resume the loop", "model": "fable"}


def test_hold_for_reset_is_off_unless_enabled(tmp_path, monkeypatch):
    monkeypatch.setattr(accounts, "CONF_PATH", tmp_path / "statusline.conf")
    monkeypatch.delenv("ACCOUNTS_HOLD_FOR_RESET", raising=False)

    assert accounts.hold_for_reset_enabled() is False


def fake_board(monkeypatch, rows, *, limits=None, excluded=(), needs_login=()):
    blobs = {
        "accounts": {
            label: {"email": f"{label}@example.com", "org_uuid": label}
            for label in rows
        }
    }
    resets = {
        f"{label}@example.com|{label}": row for label, row in rows.items()
    }
    monkeypatch.setattr(accounts, "load_blobs", lambda: blobs)
    monkeypatch.setattr(accounts, "load_resets", lambda: resets)
    monkeypatch.setattr(accounts, "load_session_limits", lambda _now: limits or {})
    monkeypatch.setattr(accounts, "excluded_labels", lambda: set(excluded))
    monkeypatch.setattr(
        accounts,
        "entry_needs_login",
        lambda entry, _now: entry["org_uuid"] in needs_login,
    )


def at(hours: float) -> str:
    return (NOW + timedelta(hours=hours)).isoformat()


def ts(hours: float) -> float:
    return (NOW + timedelta(hours=hours)).timestamp()


def test_the_wake_time_is_the_soonest_reset_on_the_board(monkeypatch):
    fake_board(
        monkeypatch,
        {"a": {"five_hour_reset": at(1.0)}, "b": {"five_hour_reset": at(0.5)}},
    )

    assert accounts.next_routable_at(now_ts=NOW.timestamp()) == ts(0.5)


def test_a_reset_already_behind_us_is_not_a_wake_time(monkeypatch):
    fake_board(monkeypatch, {"a": {"five_hour_reset": at(-1.0)}})

    assert accounts.next_routable_at(now_ts=NOW.timestamp()) is None


def test_a_paced_account_out_for_today_wakes_the_board_at_midnight(monkeypatch):
    fake_board(monkeypatch, {"team-1": {}, "team-2": {}})
    midnight = ts(5.0)
    standing = {"team-1": (2.0, 1.0, ts(48.0)), "team-2": (0.0, 1.0, ts(48.0))}
    pace = accounts.Pace(frozenset(standing), 2.0, 2.0, ts(-19.0), midnight, standing=standing)
    monkeypatch.setattr(accounts, "pacing_today", lambda **_kw: pace)

    assert accounts.next_routable_at(now_ts=NOW.timestamp()) == midnight


def test_only_a_fable_session_waits_for_the_fable_window(monkeypatch):
    fake_board(monkeypatch, {"a": {"fable_reset": at(1.0)}})

    assert accounts.next_routable_at(now_ts=NOW.timestamp()) is None
    assert accounts.next_routable_at(require_fable=True, now_ts=NOW.timestamp()) == ts(1.0)


def test_a_detected_limit_expiring_is_a_wake_time(monkeypatch):
    fake_board(monkeypatch, {"a": {}}, limits={"a@example.com|a": {"expires_at": ts(2.0)}})

    assert accounts.next_routable_at(now_ts=NOW.timestamp()) == ts(2.0)


def test_only_a_fable_session_waits_for_a_fable_limit_marker(monkeypatch):
    fake_board(
        monkeypatch,
        {"a": {}},
        limits={"a@example.com|a|fable": {"expires_at": ts(2.0)}},
    )

    assert accounts.next_routable_at(now_ts=NOW.timestamp()) is None
    assert accounts.next_routable_at(require_fable=True, now_ts=NOW.timestamp()) == ts(2.0)


@pytest.mark.parametrize("blocked", ["excluded", "needs_login"])
def test_an_account_that_cannot_route_is_not_waited_for(blocked, monkeypatch):
    fake_board(
        monkeypatch,
        {"a": {"five_hour_reset": at(2.0)}, "b": {"five_hour_reset": at(0.5)}},
        excluded={"b"} if blocked == "excluded" else (),
        needs_login={"b"} if blocked == "needs_login" else (),
    )

    assert accounts.next_routable_at(now_ts=NOW.timestamp()) == ts(2.0)


@pytest.mark.parametrize(
    ("five_hour", "seven_day", "reached"),
    [
        (99.9, 0.0, False),
        (100.0, 0.0, True),
        (0.0, 99.9, False),
        (0.0, 100.0, True),
        (None, 100.0, True),
    ],
)
def test_profile_session_limit_uses_either_rate_window_boundary(
    five_hour,
    seven_day,
    reached,
    monkeypatch,
):
    monkeypatch.setattr(accounts, "load_blobs", lambda: {})
    monkeypatch.setattr(
        accounts,
        "route_rows",
        lambda *_args: [
            {"label": "work", "five_hour": five_hour, "seven_day": seven_day}
        ],
    )

    assert accounts.profile_session_limit_reached("work") is reached


@pytest.mark.parametrize(("fable", "reached"), [(99.9, False), (100.0, True), (None, False)])
def test_profile_fable_limit_uses_the_fable_boundary(fable, reached, monkeypatch):
    monkeypatch.setattr(accounts, "load_blobs", lambda: {})
    monkeypatch.setattr(
        accounts,
        "route_rows",
        lambda *_args: [
            {"label": "work", "five_hour": 0.0, "seven_day": 0.0, "fable": fable}
        ],
    )

    assert accounts.profile_fable_limit_reached("work") is reached


def test_hard_session_limit_bypasses_a_forced_exhausted_pin(monkeypatch):
    exhausted = {"label": "pinned"}
    safe = {"label": "safe"}
    selections = []

    def select_once(**kwargs):
        selections.append(kwargs)
        return exhausted if len(selections) == 1 else safe

    monkeypatch.setattr(accounts, "_select_profile_once", select_once)
    monkeypatch.setattr(accounts, "hard_session_limit_enabled", lambda: True)
    monkeypatch.setattr(
        accounts,
        "profile_session_limit_reached",
        lambda label: label == "pinned",
    )

    assert accounts.select_profile(force_label="pinned") == safe
    assert selections[1]["avoid_labels"] == {"pinned"}
    assert selections[1]["force_label"] is None
    assert selections[1]["ignore_policy"] is True


@pytest.mark.parametrize(
    ("leaves", "window"),
    [
        (accounts.profile_session_limit_reached, "five_hour"),
        (accounts.profile_near_wall, "five_hour"),
        (accounts.profile_fable_limit_reached, "fable"),
    ],
    ids=["hard-limit", "near-wall", "fable"],
)
def test_a_running_session_stays_on_a_window_that_reset_however_long_the_poll_is_overdue(leaves, window, monkeypatch):
    reset = time.time() - 360
    row = {
        "five_hour_pct": 5.0,
        "seven_day_pct": 5.0,
        f"{window}_pct": 100.0,
        f"{window}_reset": datetime.fromtimestamp(reset, tz=timezone.utc).isoformat(),
        "last_seen": reset - 60,
    }
    entry = {"blob": _live_blob("work"), "email": "work@x", "org_uuid": "org-work"}
    monkeypatch.setattr(accounts, "load_blobs", lambda: {"accounts": {"work": entry}})
    monkeypatch.setattr(accounts, "load_resets", lambda: {"work@x|org-work": row})
    monkeypatch.setattr(accounts, "load_session_limits", lambda _now: {})

    assert leaves("work") is False


def test_a_limit_read_long_after_its_window_reset_holds_for_the_fallback():
    detected_at = NOW.timestamp() + 360.0

    assert accounts.limit_expires_at(NOW, detected_at) == detected_at + accounts.SESSION_LIMIT_FALLBACK_S


@pytest.mark.parametrize(
    ("mark", "window", "key"),
    [
        (accounts.mark_session_limit, "five_hour_reset", "work@example.com|org-work"),
        (accounts.mark_fable_limit, "fable_reset", "work@example.com|org-work|fable"),
    ],
    ids=["session", "fable"],
)
def test_a_limit_read_just_after_its_window_reset_holds_for_the_first_five_minutes(
    mark, window, key, tmp_path, monkeypatch
):
    monkeypatch.setattr(accounts, "load_resets", lambda: {"work@example.com|org-work": {window: NOW.isoformat()}})
    monkeypatch.setattr(accounts, "SESSION_LIMITS_PATH", tmp_path / "session-limits.json")
    monkeypatch.setattr(accounts, "LOCK_PATH", tmp_path / "accounts.lock")
    monkeypatch.setattr(accounts, "_lock_depth", 0)

    mark("work@example.com", "org-work", now_ts=NOW.timestamp() + 60.0)

    assert json.loads((tmp_path / "session-limits.json").read_text())[key]["expires_at"] == NOW.timestamp() + 300.0


def test_mark_session_limit_quarantines_stale_usage_until_reset(
    tmp_path,
    monkeypatch,
):
    resets_path = tmp_path / "account-resets.json"
    limits_path = tmp_path / "session-limits.json"
    resets_path.write_text(
        json.dumps(
            {
                "work@example.com|org-work": {
                    "email": "work@example.com",
                    "org_uuid": "org-work",
                    "five_hour_pct": 15.0,
                    "five_hour_reset": "2026-07-30T04:20:00+00:00",
                    "seven_day_pct": 50.0,
                    "fable_pct": 65.0,
                    "last_seen": 100.0,
                }
            }
        )
    )
    monkeypatch.setattr(accounts, "RESETS_PATH", resets_path)
    monkeypatch.setattr(accounts, "SESSION_LIMITS_PATH", limits_path)
    monkeypatch.setattr(accounts, "LOCK_PATH", tmp_path / "accounts.lock")
    monkeypatch.setattr(accounts, "_lock_depth", 0)

    accounts.mark_session_limit(
        "work@example.com",
        "org-work",
        now_ts=1_785_381_600.0,
    )

    reset_row = json.loads(resets_path.read_text())["work@example.com|org-work"]
    assert reset_row["five_hour_pct"] == 15.0
    block = json.loads(limits_path.read_text())["work@example.com|org-work"]
    assert block == {
        "detected_at": 1_785_381_600.0,
        "expires_at": 1_785_385_200.0,
    }

    reset_row["five_hour_pct"] = 20.0
    reset_row["last_seen"] = 1_785_381_700.0
    resets_path.write_text(
        json.dumps({"work@example.com|org-work": reset_row})
    )
    monkeypatch.setattr(accounts, "load_resets", lambda: json.loads(resets_path.read_text()))
    rows = accounts.route_rows(
        {
            "accounts": {
                "work": {
                    "blob": _live_blob("work"),
                    "email": "work@example.com",
                    "org_uuid": "org-work",
                }
            }
        },
        None,
        1_785_381_700.0,
    )

    assert rows[0]["five_hour"] == 100.0


def test_mark_fable_limit_only_quarantines_fable_until_its_reset(
    tmp_path,
    monkeypatch,
):
    resets_path = tmp_path / "account-resets.json"
    limits_path = tmp_path / "session-limits.json"
    resets_path.write_text(
        json.dumps(
            {
                "work@example.com|org-work": {
                    "email": "work@example.com",
                    "org_uuid": "org-work",
                    "five_hour_pct": 15.0,
                    "seven_day_pct": 50.0,
                    "fable_pct": 65.0,
                    "fable_reset": "2026-07-30T09:20:00+00:00",
                    "last_seen": 1_785_381_600.0,
                }
            }
        )
    )
    monkeypatch.setattr(accounts, "RESETS_PATH", resets_path)
    monkeypatch.setattr(accounts, "SESSION_LIMITS_PATH", limits_path)
    monkeypatch.setattr(accounts, "LOCK_PATH", tmp_path / "accounts.lock")
    monkeypatch.setattr(accounts, "_lock_depth", 0)

    accounts.mark_fable_limit(
        "work@example.com",
        "org-work",
        now_ts=1_785_381_600.0,
    )

    block = json.loads(limits_path.read_text())[
        "work@example.com|org-work|fable"
    ]
    assert block == {
        "detected_at": 1_785_381_600.0,
        "expires_at": 1_785_403_200.0,
    }
    rows = accounts.route_rows(
        {
            "accounts": {
                "work": {
                    "blob": _live_blob("work"),
                    "email": "work@example.com",
                    "org_uuid": "org-work",
                }
            }
        },
        None,
        1_785_381_700.0,
    )

    assert rows[0]["five_hour"] == 15.0
    assert rows[0]["seven_day"] == 50.0
    assert rows[0]["fable"] == 100.0


def test_cli_help_describes_hard_force_and_live_supervision(monkeypatch, capsys):
    monkeypatch.setattr(accounts, "retire_legacy_route_agent", lambda: None)

    with pytest.raises(SystemExit) as exit_info:
        accounts.main(["--help"])

    assert exit_info.value.code == 0
    output = capsys.readouterr().out
    assert "force every supervised session onto <label>" in output
    assert "route each new session to the freshest account; running ones stay" in " ".join(output.split())
    assert "5h/7d/fable headroom" in output
    assert "prefer <label> while quota is safe" not in output


class TestBlobAccessToken:
    def test_nested(self):
        blob = json.dumps({"claudeAiOauth": {"accessToken": "tok-1"}})
        assert accounts.blob_access_token(blob) == "tok-1"

    def test_flat(self):
        assert accounts.blob_access_token(json.dumps({"accessToken": "tok-2"})) == "tok-2"

    def test_invalid(self):
        assert accounts.blob_access_token("not json") is None
        assert accounts.blob_access_token(json.dumps(["nope"])) is None


class TestCredExpiry:
    def test_blob_refresh_expiry_ms_to_seconds(self):
        blob = json.dumps({"claudeAiOauth": {"refreshTokenExpiresAt": 1784337371728}})
        assert accounts.blob_refresh_expiry(blob) == 1784337371  # ms floored to s

    def test_blob_refresh_expiry_missing(self):
        assert accounts.blob_refresh_expiry(json.dumps({"claudeAiOauth": {}})) is None
        assert accounts.blob_refresh_expiry("not json") is None

    def test_blob_refresh_expiry_flat(self):
        assert accounts.blob_refresh_expiry(json.dumps({"refreshTokenExpiresAt": 2000000000000})) == 2000000000


class TestPickRoute:
    NOW = 1_784_000_000.0
    VAULT = {"tokens": {
        "gmail": {"token": "sk-ant-gmail-tok", "expires_at": NOW + 1000},
        "ymail": {"token": "sk-ant-ymail-tok", "expires_at": NOW - 1},  # expired token
    }}

    def test_best_with_token_wins(self):
        rows = [accounts_row("alumni", 5.0), accounts_row("gmail", 20.0), accounts_row("ymail", 1.0)]
        # alumni has no token, ymail's token is expired -> gmail
        assert accounts.pick_route(rows, self.VAULT, set(), self.NOW, None) == ("gmail", "sk-ant-gmail-tok")

    def test_pin_overrides_headroom(self):
        rows = [accounts_row("alumni", 5.0), accounts_row("gmail", 90.0)]
        assert accounts.pick_route(rows, self.VAULT, set(), self.NOW, "gmail")[0] == "gmail"

    def test_excluded_skipped(self):
        rows = [accounts_row("gmail", 5.0)]
        assert accounts.pick_route(rows, self.VAULT, {"gmail"}, self.NOW, None) is None

    def test_expired_cred_row_skipped(self):
        rows = [accounts_row("gmail", 5.0, expired=True)]
        assert accounts.pick_route(rows, self.VAULT, set(), self.NOW, None) is None

    def test_no_tokens_none(self):
        rows = [accounts_row("alumni", 5.0)]
        assert accounts.pick_route(rows, self.VAULT, set(), self.NOW, None) is None


class TestPickProfileRoute:
    def test_best_eligible_account_wins(self):
        rows = [accounts_row("gmail", 5.0), accounts_row("work", 20.0)]
        assert accounts.pick_profile_route(rows, set(), None) == "gmail"

    def test_capped_and_excluded_accounts_are_skipped(self):
        rows = [
            accounts_row("weekly-wall", 1.0, seven_day=100.0),
            accounts_row("excluded", 2.0),
            accounts_row("work", 20.0),
        ]
        assert accounts.pick_profile_route(rows, {"excluded"}, None) == "work"

    def test_pin_is_preferred_while_it_has_headroom(self):
        rows = [accounts_row("gmail", 5.0), accounts_row("work", 79.0)]
        assert accounts.pick_profile_route(rows, set(), "work") == "work"
        rows[1]["expired"] = True
        assert accounts.pick_profile_route(rows, set(), "work") == "gmail"

    def test_pin_falls_back_before_quota_is_exhausted(self):
        rows = [accounts_row("gmail", 5.0), accounts_row("work", 90.0)]
        assert accounts.pick_profile_route(rows, set(), "work") == "gmail"

    def test_fable_pin_falls_back_when_fable_window_is_exhausted(self):
        rows = [
            accounts_row("gmail", 20.0, seven_day=20.0, fable=20.0),
            accounts_row("work", 10.0, seven_day=10.0, fable=100.0),
        ]
        assert accounts.pick_profile_route(
            rows,
            set(),
            "work",
            require_fable=True,
        ) == "gmail"

    def test_fable_route_ignores_general_advisory_ceilings(self):
        rows = [
            accounts_row(
                "fable-ready",
                100.0,
                seven_day=100.0,
                fable=99.0,
            )
        ]

        assert accounts.pick_profile_route(rows, set(), None) is None
        assert accounts.pick_profile_route(
            rows,
            set(),
            None,
            require_fable=True,
        ) == "fable-ready"

    def test_forced_pin_ignores_quota_and_exclusions(self):
        rows = [
            accounts_row("safe", 5.0, seven_day=5.0),
            accounts_row("work", 100.0, seven_day=100.0, fable=99.0),
        ]

        assert accounts.pick_profile_route(
            rows,
            {"work"},
            "work",
            require_fable=True,
            force_pin=True,
        ) == "work"

    def test_forced_fable_pin_rejects_a_full_fable_window(self):
        rows = [
            accounts_row("work", 10.0, seven_day=10.0, fable=100.0),
        ]

        assert accounts.pick_profile_route(
            rows,
            set(),
            "work",
            require_fable=True,
            force_pin=True,
        ) is None

    def test_forced_pin_rejects_an_expired_account(self):
        rows = [
            accounts_row(
                "work",
                10.0,
                expired=True,
                seven_day=10.0,
                fable=10.0,
            ),
        ]

        assert accounts.pick_profile_route(
            rows,
            {"work"},
            "work",
            require_fable=True,
            force_pin=True,
        ) is None

    def test_automatic_route_skips_stale_usage(self):
        rows = [
            accounts_row("stale", 1.0, stale=True),
            accounts_row("fresh", 20.0),
        ]

        assert accounts.pick_profile_route(rows, set(), None) == "fresh"

    def test_forced_pin_ignores_stale_usage(self):
        rows = [
            accounts_row("fresh", 5.0),
            accounts_row("stale", 100.0, stale=True),
        ]

        assert accounts.pick_profile_route(
            rows,
            set(),
            "stale",
            force_pin=True,
        ) == "stale"


class TestSessionRouting:
    def test_parallel_launches_share_the_freshest_account(self):
        rows = [
            accounts_row("safe", 10.0, seven_day=10.0),
            accounts_row("work", 20.0, seven_day=20.0),
        ]

        ranked = accounts.rank_profile_rows(rows)

        assert [row["label"] for row in ranked] == ["safe", "work"]

    def test_equal_general_rank_breaks_on_label(self):
        rows = [
            accounts_row("zulu", 10.0, seven_day=20.0),
            accounts_row("alpha", 10.0, seven_day=20.0),
        ]

        ranked = accounts.rank_profile_rows(rows)

        assert [row["label"] for row in ranked] == ["alpha", "zulu"]

    @staticmethod
    def _wire_selection(tmp_path, monkeypatch, rows, leases):
        blobs = {
            "accounts": {
                row["label"]: {"blob": _live_blob(row["label"]), "email": f"{row['label']}@x", "org_uuid": f"org-{row['label']}"}
                for row in rows
            }
        }
        monkeypatch.setattr(accounts, "LOCK_PATH", tmp_path / "accounts.lock")
        monkeypatch.setattr(accounts, "_lock_depth", 0)
        monkeypatch.setattr(accounts, "load_blobs", lambda: blobs)
        monkeypatch.setattr(accounts, "sync_profile_credentials", lambda value, persist: set())
        monkeypatch.setattr(accounts, "load_mode", lambda: {"mode": "auto", "label": None})
        monkeypatch.setattr(accounts, "route_rows", lambda *_args: list(rows))
        monkeypatch.setattr(accounts, "load_session_leases", lambda *_args: list(leases))
        monkeypatch.setattr(accounts, "save_session_leases", lambda value: leases.__setitem__(slice(None), value))
        monkeypatch.setattr(accounts, "verify_entry_auth", lambda *_args: "ok")
        monkeypatch.setattr(accounts, "ensure_native_profile", lambda label, _entry: tmp_path / label)
        monkeypatch.setattr(accounts, "excluded_labels", set)
        monkeypatch.delenv("ACCOUNTS_PIN", raising=False)

    def test_parallel_launches_spread_over_the_accounts_with_room(self, tmp_path, monkeypatch):
        leases = []
        self._wire_selection(
            tmp_path,
            monkeypatch,
            [accounts_row("first", 10.0, seven_day=10.0), accounts_row("second", 20.0, seven_day=20.0)],
            leases,
        )

        picked = [accounts.select_profile(lease_pid=100 + n)["label"] for n in range(50)]

        # Room per live session: first has 70 points, second 60, so they split 50 launches about 27 to 23.
        assert sorted(collections.Counter(picked).values()) == [23, 27]
        assert len(leases) == 50

    def test_a_crowd_spreads_when_every_account_is_past_its_ceiling(self, tmp_path, monkeypatch):
        self._wire_selection(
            tmp_path,
            monkeypatch,
            [accounts_row("first", 82.0, seven_day=10.0), accounts_row("second", 92.0, seven_day=10.0)],
            [],
        )

        picked = [accounts.select_profile(lease_pid=100 + n)["label"] for n in range(12)]

        # 15 and 5 points short of the 97% hard wall.
        assert collections.Counter(picked) == {"first": 9, "second": 3}

    def test_forty_sessions_leaving_a_wall_at_once_spread_over_the_accounts_with_room(self, tmp_path, monkeypatch):
        leases = [{"pid": n, "session_id": f"s{n}", "label": "walled", "model_family": "general"} for n in range(40)]
        self._wire_selection(
            tmp_path,
            monkeypatch,
            [
                accounts_row("walled", 92.0, seven_day=30.0),
                accounts_row("a", 10.0, seven_day=10.0),
                accounts_row("b", 20.0, seven_day=10.0),
                accounts_row("c", 30.0, seven_day=10.0),
            ],
            leases,
        )

        for n in range(40):
            accounts.select_profile(
                avoid_labels={"walled"}, lease_pid=n, depart_from="walled", margin_pct=accounts.HANDOFF_MARGIN_PCT
            )

        # Each move counts the ones before it: 70, 60 and 50 points of room take about 16, 13 and 11.
        assert collections.Counter(lease["label"] for lease in leases) == {"a": 16, "b": 13, "c": 11}

    def test_fable_selection_prefers_lowest_fable_utilization(self):
        rows = [
            accounts_row("low-fable", 75.0, seven_day=10.0, fable=10.0),
            accounts_row("low-general", 20.0, seven_day=20.0, fable=20.0),
        ]

        ranked = accounts.rank_profile_rows(rows, require_fable=True)

        assert [row["label"] for row in ranked] == ["low-fable", "low-general"]

    def test_general_fallback_ignores_fable_mode_ranking(self, tmp_path, monkeypatch):
        blobs = {
            "accounts": {
                "fable": {
                    "blob": _live_blob("fable"),
                    "email": "fable@x",
                    "org_uuid": "org-fable",
                },
                "general": {
                    "blob": _live_blob("general"),
                    "email": "general@x",
                    "org_uuid": "org-general",
                },
            }
        }
        rows = [
            accounts_row("fable", 70.0, seven_day=60.0, fable=10.0),
            accounts_row("general", 10.0, seven_day=20.0, fable=90.0),
        ]
        monkeypatch.setattr(accounts, "locked", nullcontext)
        monkeypatch.setattr(accounts, "load_blobs", lambda: blobs)
        monkeypatch.setattr(
            accounts,
            "sync_profile_credentials",
            lambda *_args, **_kwargs: set(),
        )
        monkeypatch.setattr(
            accounts,
            "load_mode",
            lambda: {"mode": "fable", "label": None},
        )
        monkeypatch.setattr(accounts, "route_rows", lambda *_args: list(rows))
        monkeypatch.setattr(accounts, "load_session_leases", lambda: [])
        monkeypatch.setattr(accounts, "verify_entry_auth", lambda *_args: "ok")
        monkeypatch.setattr(
            accounts,
            "ensure_native_profile",
            lambda label, _entry: tmp_path / label,
        )
        monkeypatch.setattr(accounts, "excluded_labels", set)

        selected = accounts.select_profile(prefer_fable=False)

        assert selected["label"] == "general"

    def test_forced_label_can_reuse_a_stale_live_profile(
        self,
        tmp_path,
        monkeypatch,
    ):
        blobs = {
            "accounts": {
                "current": {
                    "blob": _live_blob("current"),
                    "email": "current@x",
                    "org_uuid": "org-current",
                }
            }
        }
        rows = [
            accounts_row(
                "current",
                20.0,
                seven_day=20.0,
                stale=True,
            )
        ]
        monkeypatch.setattr(accounts, "locked", nullcontext)
        monkeypatch.setattr(accounts, "load_blobs", lambda: blobs)
        monkeypatch.setattr(
            accounts,
            "sync_profile_credentials",
            lambda *_args, **_kwargs: set(),
        )
        monkeypatch.setattr(
            accounts,
            "load_mode",
            lambda: {"mode": "fable", "label": None},
        )
        monkeypatch.setattr(accounts, "route_rows", lambda *_args: list(rows))
        monkeypatch.setattr(accounts, "load_session_leases", lambda: [])
        monkeypatch.setattr(accounts, "verify_entry_auth", lambda *_args: "ok")
        monkeypatch.setattr(
            accounts,
            "ensure_native_profile",
            lambda label, _entry: tmp_path / label,
        )
        monkeypatch.setattr(accounts, "excluded_labels", set)

        selected = accounts.select_profile(
            require_fable=False,
            prefer_fable=False,
            force_label="current",
        )

        assert selected["label"] == "current"


class TestHandoffTarget:
    def _wire(self, monkeypatch, rows, *, mode="auto", label=None):
        monkeypatch.setattr(accounts, "load_blobs", lambda: {"accounts": {}})
        monkeypatch.setattr(accounts, "route_rows", lambda *_args: rows)
        monkeypatch.setattr(
            accounts,
            "load_mode",
            lambda: {"mode": mode, "label": label},
        )
        monkeypatch.setattr(accounts, "load_session_leases", lambda: [])
        monkeypatch.setattr(accounts, "excluded_labels", set)
        monkeypatch.delenv("ACCOUNTS_PIN", raising=False)

    def test_live_session_follows_a_new_safe_pin(self, monkeypatch):
        rows = [
            accounts_row("first", 10.0, seven_day=10.0),
            accounts_row("second", 20.0, seven_day=20.0),
        ]
        self._wire(monkeypatch, rows, mode="set", label="second")

        assert accounts.handoff_target(
            "first",
            require_fable=False,
        ) == "second"

    def test_stale_current_fable_hands_off_to_a_fresh_candidate(
        self,
        monkeypatch,
    ):
        rows = [
            accounts_row(
                "current",
                10.0,
                seven_day=10.0,
                fable=10.0,
                stale=True,
            ),
            accounts_row(
                "fresh",
                20.0,
                seven_day=20.0,
                fable=20.0,
            ),
        ]
        self._wire(monkeypatch, rows)

        assert accounts.handoff_target(
            "current",
            require_fable=True,
        ) == "fresh"

    def test_set_mode_moves_to_exhausted_target(self, monkeypatch):
        rows = [
            accounts_row("first", 100.0, seven_day=100.0),
            accounts_row("second", 20.0, seven_day=20.0),
        ]
        self._wire(monkeypatch, rows, mode="set", label="first")

        assert accounts.handoff_target(
            "second",
            require_fable=False,
        ) == "first"

    def test_a_session_leaving_its_wall_counts_the_ones_there_when_every_account_is_past_its_ceiling(self, monkeypatch):
        rows = [accounts_row(label, pct, seven_day=10.0) for label, pct in (("full", 100.0), ("a", 85.0), ("b", 86.0))]
        self._wire(monkeypatch, rows)
        monkeypatch.setattr(accounts, "load_session_leases", lambda: [{"pid": 1, "label": "a"}])

        assert accounts.handoff_target("full", require_fable=False) == "b"

    def test_auto_mode_hands_a_leaving_session_to_the_freshest_account(
        self, monkeypatch
    ):
        rows = [
            accounts_row("first", 10.0, seven_day=10.0),
            accounts_row("second", 20.0, seven_day=20.0),
        ]
        self._wire(monkeypatch, rows)

        assert accounts.handoff_target(
            "second",
            require_fable=False,
        ) == "first"

    def test_fable_session_stays_until_the_fable_window_is_full(self, monkeypatch):
        rows = [
            accounts_row("current", 10.0, seven_day=10.0, fable=99.0),
            accounts_row("other", 10.0, seven_day=10.0, fable=1.0),
        ]
        self._wire(monkeypatch, rows, mode="fable")

        assert accounts.handoff_target(
            "current",
            require_fable=True,
        ) is None

    def test_fable_session_switches_when_the_fable_window_is_full(self, monkeypatch):
        rows = [
            accounts_row("current", 10.0, seven_day=10.0, fable=100.0),
            accounts_row("other", 10.0, seven_day=10.0, fable=82.0),
        ]
        self._wire(monkeypatch, rows, mode="fable")

        assert accounts.handoff_target(
            "current",
            require_fable=True,
        ) == "other"

    # Reversal of "ignores general window ceilings": a rate-wall 429 costs the
    # turn plus an hours-long lockout, so near-wall fable sessions depart too.
    @pytest.mark.parametrize(
        ("five_hour", "seven_day"),
        [(100.0, 20.0), (20.0, 100.0)],
    )
    def test_fable_session_departs_a_rate_wall(
        self,
        five_hour,
        seven_day,
        monkeypatch,
    ):
        rows = [
            accounts_row(
                "current",
                five_hour,
                seven_day=seven_day,
                fable=99.0,
            ),
            accounts_row("other", 10.0, seven_day=20.0, fable=1.0),
        ]
        self._wire(monkeypatch, rows, mode="fable")

        assert accounts.handoff_target(
            "current",
            require_fable=True,
        ) == "other"

    @staticmethod
    def _pace(standing):
        """A pace on today's UTC day over STANDING (key -> burned, share)."""
        day_end = (time.time() // DAY + 1) * DAY
        standing = {key: (burned, share, time.time() + 3 * DAY) for key, (burned, share) in standing.items()}
        return accounts.Pace(frozenset(standing), 8.0, 0.0, day_end - DAY, day_end, standing=standing)

    def test_a_fable_session_stays_on_a_paced_account_past_its_share(self, monkeypatch):
        rows = [
            accounts_row("team-1", 5.0, seven_day=30.0, fable=10.0),
            accounts_row("team-2", 0.0, seven_day=30.0, fable=0.0),
        ]
        self._wire(monkeypatch, rows)
        pace = self._pace({"team-1": (5.0, 4.0), "team-2": (0.0, 4.0)})
        monkeypatch.setattr(accounts, "pacing_today", lambda rows=None, now=None: pace)

        assert accounts.handoff_target("team-1", require_fable=True) is None

    def test_a_session_does_not_count_itself_against_its_own_account(self, monkeypatch):
        rows = [accounts_row("team-1", 10.0, seven_day=10.0), accounts_row("team-2", 10.0, seven_day=10.0)]
        self._wire(monkeypatch, rows)
        monkeypatch.setattr(accounts, "load_session_leases", lambda: [{"pid": 1, "label": "team-1"}])

        assert accounts.handoff_target("team-1", require_fable=False) is None

    def test_an_account_that_runs_to_its_wall_counts_its_last_points_as_room(self, monkeypatch):
        rows = [
            accounts_row("team", 92.0, seven_day=30.0),
            {**accounts_row("max-1", 0.0, seven_day=91.0), "seven_day_cap": 100.0},
        ]
        self._wire(monkeypatch, rows)

        # Nine points of room against the wall's minus twelve buys more than the 15-point margin.
        assert accounts.handoff_target("team", require_fable=False, margin_pct=accounts.HANDOFF_MARGIN_PCT) == "max-1"

    def test_a_crowded_paced_account_passes_the_next_session_on_to_the_route_order(self, monkeypatch):
        rows = [accounts_row("team-1", 70.0, seven_day=10.0), accounts_row("max-1", 10.0, seven_day=10.0)]
        self._wire(monkeypatch, rows)
        monkeypatch.setenv("ACCOUNTS_ROUTE_ORDER", "max-*")
        monkeypatch.setattr(accounts, "route_order", lambda: ["max-*"])
        pace = self._pace({"team-1": (0.0, 4.0)})
        monkeypatch.setattr(accounts, "pacing_today", lambda rows=None, now=None: pace)
        monkeypatch.setattr(
            accounts, "load_session_leases", lambda: [{"pid": n, "label": "team-1"} for n in range(10)]
        )

        # Ten points of five-hour room for the eleventh session is under one point a session.
        assert accounts.handoff_target("team-2", require_fable=False) == "max-1"

    @pytest.mark.parametrize(
        ("label", "standing", "wanted"),
        [
            ("max-1", (0.0, 4.0), False),
            ("team-1", (0.0, 4.0), False),
            ("team-1", (4.0, 4.0), True),
        ],
        ids=["max-while-the-teams-lead", "team-that-leads", "team-past-its-share"],
    )
    def test_a_cold_session_moves_only_off_an_account_work_should_not_go_to(self, monkeypatch, label, standing, wanted):
        rows = [
            accounts_row("team-1", 10.0, seven_day=30.0),
            accounts_row("team-2", 10.0, seven_day=30.0),
            accounts_row("max-1", 10.0, seven_day=50.0),
        ]
        self._wire(monkeypatch, rows)
        pace = self._pace({"team-1": standing, "team-2": standing})
        monkeypatch.setattr(accounts, "pacing_today", lambda rows=None, now=None: pace)

        assert accounts.rehome_wanted(label) is wanted

    def test_a_cold_session_leaves_an_excluded_account(self, monkeypatch):
        self._wire(monkeypatch, [accounts_row("max-1", 10.0, seven_day=10.0), accounts_row("max-2", 10.0, seven_day=10.0)])
        monkeypatch.setattr(accounts, "excluded_labels", lambda: {"max-1"})
        monkeypatch.setattr(accounts, "pacing_today", lambda rows=None, now=None: None)

        assert (accounts.rehome_wanted("max-1"), accounts.rehome_wanted("max-2")) == (True, False)

    def test_a_cold_session_leaves_an_account_whose_login_or_plan_is_dead(self, monkeypatch):
        dead = {**accounts_row("max-1", 10.0, seven_day=10.0), "expired": True}
        self._wire(monkeypatch, [dead, accounts_row("max-2", 10.0, seven_day=10.0)])
        monkeypatch.setattr(accounts, "pacing_today", lambda rows=None, now=None: None)

        assert (accounts.rehome_wanted("max-1"), accounts.rehome_wanted("max-2")) == (True, False)

    def test_a_cold_session_stays_on_a_team_account_too_full_for_new_work(self, monkeypatch):
        rows = [accounts_row("team-1", 85.0, seven_day=30.0), accounts_row("team-2", 10.0, seven_day=30.0)]
        self._wire(monkeypatch, rows)
        pace = self._pace({"team-1": (0.0, 4.0), "team-2": (0.0, 4.0)})
        monkeypatch.setattr(accounts, "pacing_today", lambda rows=None, now=None: pace)

        assert accounts.rehome_wanted("team-1") is False

    def test_fable_session_ignores_advisory_usage_below_the_threshold(
        self,
        monkeypatch,
    ):
        rows = [
            accounts_row(
                "current",
                accounts.DEPART_PCT - 0.1,
                seven_day=10.0,
                fable=99.0,
            ),
            accounts_row("other", 10.0, seven_day=20.0, fable=1.0),
        ]
        self._wire(monkeypatch, rows, mode="fable")

        assert accounts.handoff_target(
            "current",
            require_fable=True,
        ) is None

    def test_fable_departure_leaves_the_lowest_fable_account(self, monkeypatch):
        # The incident shape: fable mode parks sessions on the lowest-fable
        # account, so the walled row ranks first and must not pick itself.
        rows = [
            accounts_row("current", 95.0, seven_day=10.0, fable=1.0),
            accounts_row("other", 10.0, seven_day=20.0, fable=50.0),
        ]
        self._wire(monkeypatch, rows, mode="fable")

        assert accounts.handoff_target(
            "current",
            require_fable=True,
        ) == "other"

    def test_fable_departure_fires_exactly_at_the_threshold(self, monkeypatch):
        rows = [
            accounts_row(
                "current",
                accounts.DEPART_PCT,
                seven_day=10.0,
                fable=99.0,
            ),
            accounts_row("other", 10.0, seven_day=20.0, fable=1.0),
        ]
        self._wire(monkeypatch, rows, mode="fable")

        assert accounts.handoff_target(
            "current",
            require_fable=True,
        ) == "other"

    def test_fable_departure_stays_without_enough_gain(self, monkeypatch):
        rows = [
            accounts_row("current", 95.0, seven_day=10.0, fable=99.0),
            accounts_row(
                "other",
                95.0 - accounts.HANDOFF_MARGIN_PCT + 1.0,
                seven_day=20.0,
                fable=1.0,
            ),
        ]
        self._wire(monkeypatch, rows, mode="fable")

        assert accounts.handoff_target(
            "current",
            require_fable=True,
        ) is None

    def test_fable_departure_accepts_exactly_the_margin(self, monkeypatch):
        rows = [
            accounts_row("current", 95.0, seven_day=10.0, fable=99.0),
            accounts_row(
                "other",
                95.0 - accounts.HANDOFF_MARGIN_PCT,
                seven_day=20.0,
                fable=1.0,
            ),
        ]
        self._wire(monkeypatch, rows, mode="fable")

        assert accounts.handoff_target(
            "current",
            require_fable=True,
        ) == "other"

    def test_fable_departure_never_lands_on_a_walled_peer(self, monkeypatch):
        rows = [
            accounts_row("current", 95.0, seven_day=10.0, fable=99.0),
            accounts_row("walled", 100.0, seven_day=10.0, fable=1.0),
        ]
        self._wire(monkeypatch, rows, mode="fable")

        assert accounts.handoff_target(
            "current",
            require_fable=True,
        ) is None

    def test_a_fable_session_on_an_account_that_runs_to_its_wall_stays_past_the_weekly_threshold(self, monkeypatch):
        current = accounts_row("current", 5.0, seven_day=accounts.DEPART_PCT + 5.0, fable=10.0)
        rows = [{**current, "seven_day_cap": accounts.SESSION_HARD_LIMIT_PCT}, accounts_row("other", 5.0, seven_day=5.0, fable=1.0)]
        self._wire(monkeypatch, rows, mode="fable")

        assert accounts.handoff_target("current", require_fable=True) is None

    def test_general_fallback_uses_general_headroom_in_fable_mode(
        self,
        monkeypatch,
    ):
        rows = [
            accounts_row(
                "current",
                79.0,
                seven_day=79.0,
                fable=95.0,
            ),
            accounts_row(
                "other",
                10.0,
                seven_day=10.0,
                fable=100.0,
            ),
        ]
        self._wire(monkeypatch, rows, mode="fable")

        assert accounts.handoff_target(
            "current",
            require_fable=False,
        ) == "other"

    def test_margin_rejects_a_handoff_that_buys_no_runway(self, monkeypatch):
        rows = [
            accounts_row("current", 72.1, seven_day=10.0),
            accounts_row("barely", 72.0, seven_day=10.0),
        ]
        self._wire(monkeypatch, rows)

        assert accounts.handoff_target(
            "current",
            require_fable=False,
            margin_pct=accounts.HANDOFF_MARGIN_PCT,
        ) is None

    def test_margin_allows_a_handoff_that_buys_real_runway(self, monkeypatch):
        rows = [
            accounts_row("current", 72.0, seven_day=10.0),
            accounts_row("fresh", 5.0, seven_day=5.0),
        ]
        self._wire(monkeypatch, rows)

        assert accounts.handoff_target(
            "current",
            require_fable=False,
            margin_pct=accounts.HANDOFF_MARGIN_PCT,
        ) == "fresh"

    def test_margin_is_off_for_callers_that_do_not_ask(self, monkeypatch):
        rows = [
            accounts_row("current", 72.1, seven_day=10.0),
            accounts_row("barely", 72.0, seven_day=10.0),
        ]
        self._wire(monkeypatch, rows)

        assert accounts.handoff_target(
            "current",
            require_fable=False,
        ) == "barely"


class TestRouteOrder:
    """A route order that sends work to max-b before the team accounts."""

    ORDER = ["max-b"]

    def _board(self, tmp_path, monkeypatch, rows, *, mode="auto", from_conf=False, resets=None):
        blobs = {
            "accounts": {
                row["label"]: {
                    "blob": _live_blob(row["label"]),
                    "email": f"{row['label']}@x",
                    "org_uuid": f"org-{row['label']}",
                }
                for row in rows
            }
        }
        if from_conf:
            monkeypatch.setattr(accounts, "CONF_PATH", tmp_path / "statusline.conf")
            accounts.CONF_PATH.write_text('ACCOUNTS_ROUTE_ORDER="max-*"\n')
        else:
            monkeypatch.setattr(accounts, "route_order", lambda: list(self.ORDER))
        monkeypatch.setattr(accounts, "locked", lambda blocking=True: nullcontext())
        monkeypatch.setattr(accounts, "load_blobs", lambda: blobs)
        monkeypatch.setattr(accounts, "capture_live_to_blobs", lambda _blobs: None)
        monkeypatch.setattr(
            accounts, "sync_profile_credentials", lambda *_args, **_kwargs: set()
        )
        monkeypatch.setattr(accounts, "load_mode", lambda: {"mode": mode, "label": None})
        monkeypatch.setattr(accounts, "save_mode", lambda *_args: None)
        if resets is None:
            monkeypatch.setattr(accounts, "route_rows", lambda *_args: list(rows))
        else:
            monkeypatch.setattr(accounts, "load_resets", lambda: resets)
            monkeypatch.setattr(accounts, "load_session_limits", lambda _now: {})
        monkeypatch.setattr(accounts, "load_session_leases", lambda *_args: [])
        monkeypatch.setattr(accounts, "verify_entry_auth", lambda *_args: "ok")
        monkeypatch.setattr(
            accounts, "ensure_native_profile", lambda label, _entry: tmp_path / label
        )
        monkeypatch.setattr(accounts, "excluded_labels", set)
        monkeypatch.delenv("ACCOUNTS_PIN", raising=False)

    def test_a_new_session_goes_to_a_week_only_max_account_with_less_headroom(
        self, tmp_path, monkeypatch
    ):
        # A max plan reports no five-hour figure; only its week limits it.
        polled = time.time()
        self._board(
            tmp_path,
            monkeypatch,
            [{"label": "team-a"}, {"label": "max-b"}],
            from_conf=True,
            resets={
                "team-a@x|org-team-a": {
                    "five_hour_pct": 5.0, "seven_day_pct": 60.0, "last_seen": polled,
                },
                "max-b@x|org-max-b": {
                    "five_hour_pct": None, "seven_day_pct": 65.0, "last_seen": polled,
                },
            },
        )

        assert accounts.select_profile()["label"] == "max-b"

    def test_a_max_account_at_its_weekly_ceiling_yields_to_a_team_account(self):
        rows = accounts.rank_profile_rows(
            [
                accounts_row("team-a", 5.0, seven_day=60.0),
                accounts_row("max-b", 0.0, seven_day=accounts.SEVEN_DAY_CAP_PCT),
            ],
            order=self.ORDER,
        )

        assert accounts.pick_profile_route(rows, set(), None) == "team-a"

    def test_a_fable_session_takes_the_first_group_with_fable_headroom(self):
        rows = accounts.rank_profile_rows(
            [
                accounts_row("team-a", 5.0, seven_day=10.0, fable=5.0),
                accounts_row("max-b", 5.0, seven_day=10.0, fable=60.0),
            ],
            require_fable=True,
            order=self.ORDER,
        )

        assert accounts.pick_profile_route(rows, set(), None, require_fable=True) == "max-b"

    def test_a_fable_session_skips_a_max_account_past_its_rate_ceiling(self):
        rows = accounts.rank_profile_rows(
            [
                accounts_row("team-a", 10.0, seven_day=10.0, fable=10.0),
                accounts_row("max-b", 85.0, seven_day=10.0, fable=50.0),
            ],
            require_fable=True,
            order=self.ORDER,
        )

        assert accounts.pick_profile_route(rows, set(), None, require_fable=True) == "team-a"

    def test_fable_mode_prefers_fable_headroom_within_the_order(self):
        rows = [
            accounts_row("team-a", 5.0, seven_day=10.0, fable=5.0),
            accounts_row("max-b", 5.0, seven_day=10.0, fable=60.0),
        ]

        assert accounts._fable_first(rows, self.ORDER)[0]["label"] == "max-b"

    def test_a_walled_session_skips_a_max_account_that_buys_too_little_runway(
        self, tmp_path, monkeypatch
    ):
        self._board(
            tmp_path,
            monkeypatch,
            [
                accounts_row("team-a", 93.0, seven_day=10.0),
                accounts_row("max-b", accounts.RATE_CAP_PCT - 1.0, seven_day=10.0),
                accounts_row("team-c", 5.0, seven_day=5.0),
            ],
        )

        assert accounts.handoff_target(
            "team-a",
            require_fable=False,
            margin_pct=accounts.HANDOFF_MARGIN_PCT,
        ) == "team-c"

    def test_a_session_on_a_max_account_that_can_take_work_stays(
        self, tmp_path, monkeypatch
    ):
        self._board(
            tmp_path,
            monkeypatch,
            [
                accounts_row("max-b", 60.0, seven_day=10.0),
                accounts_row("team-a", 5.0, seven_day=5.0),
            ],
        )

        assert accounts.handoff_target("max-b", require_fable=False) is None

    @pytest.mark.parametrize(
        ("command", "mode", "fable", "shown"),
        [
            (accounts.cmd_status, "auto", (5.0, 60.0), "general: max-b"),
            (accounts.cmd_auto, "auto", (5.0, 60.0), "next: max-b"),
            (accounts.cmd_fable, "fable", (5.0, 60.0), "next: max-b"),
            # No Fable headroom anywhere: `accounts fable` names the general pick.
            (accounts.cmd_fable, "fable", (100.0, 100.0), "next max-b"),
        ],
    )
    def test_the_commands_name_the_account_the_order_picks(
        self, tmp_path, monkeypatch, capsys, command, mode, fable, shown
    ):
        team_fable, max_fable = fable
        self._board(
            tmp_path,
            monkeypatch,
            [
                accounts_row("team-a", 5.0, seven_day=10.0, fable=team_fable),
                accounts_row("max-b", 60.0, seven_day=10.0, fable=max_fable),
            ],
            mode=mode,
        )

        command(types.SimpleNamespace())

        assert shown in capsys.readouterr().out

    def test_status_shows_the_order_in_force(self, tmp_path, monkeypatch, capsys):
        self._board(tmp_path, monkeypatch, [accounts_row("team-a", 5.0, seven_day=10.0)])

        accounts.cmd_status(types.SimpleNamespace())

        assert "order: max-b → rest, most room per live session first within each" in capsys.readouterr().out

    @pytest.mark.parametrize("named,shown", [([], False), (["max-b"], True)], ids=["unset", "set"])
    def test_status_names_the_accounts_accounts_run_to_wall_sends_to_their_wall(
        self, tmp_path, monkeypatch, capsys, named, shown
    ):
        self._board(tmp_path, monkeypatch, [accounts_row("max-b", 5.0, seven_day=10.0)])
        monkeypatch.setattr(accounts, "named_to_wall", lambda: list(named))

        accounts.cmd_status(types.SimpleNamespace())

        line = "to wall: max-b — take work to 100% of the week; other unpaced accounts stop at 90%"
        assert (line in capsys.readouterr().out) is shown


DAY = 86400.0
UTC_ZONE = accounts.ZoneInfo("UTC")
MIDNIGHT = datetime(2026, 11, 18, tzinfo=timezone.utc).timestamp()


def paced_row(label, seven_day, resets_at, five_hour=5.0, stale=False):
    return {
        **accounts_row(label, five_hour, seven_day=seven_day, stale=stale),
        "seven_day_resets_at": resets_at,
    }


def advance(ledger, rows, now):
    return accounts.advance_pacing(ledger, rows, now, UTC_ZONE)


class TestPacingBudget:
    """Today's pooled budget and burn, in points of weekly allowance, on a UTC day."""

    def test_each_account_brings_what_it_has_left_spread_evenly_to_its_reset(self):
        _, pace = advance(
            None,
            [
                paced_row("team-1", 4.0, MIDNIGHT + 6.5 * DAY),
                paced_row("team-2", 20.0, MIDNIGHT + 3 * DAY),
            ],
            MIDNIGHT,
        )

        assert pace.budget == pytest.approx(96.0 / 6.5 + 80.0 / 3)

    @pytest.mark.parametrize(("resets_in", "draining"), [(0.9 * DAY, {"team-2"}), (1.1 * DAY, set())], ids=["last-day", "earlier"])
    def test_an_account_in_the_last_day_of_its_week_is_drained(self, resets_in, draining):
        _, pace = accounts.advance_pacing(None, [paced_row("team-2", 20.0, MIDNIGHT + resets_in)], MIDNIGHT, UTC_ZONE)

        assert pace.draining == draining

    def test_a_draining_account_brings_all_it_has_left(self):
        _, pace = advance(None, [paced_row("team-2", 20.0, MIDNIGHT + 0.9 * DAY)], MIDNIGHT)

        assert pace.budget == pytest.approx(80.0)

    def test_an_account_that_resets_during_the_day_brings_all_it_has_left(self):
        _, pace = advance(None, [paced_row("team-2", 65.0, MIDNIGHT + 0.5 * DAY)], MIDNIGHT)

        assert pace.budget == pytest.approx(35.0)

    def test_a_reset_during_the_day_keeps_the_old_weeks_burn_and_adds_the_new_weeks_share(self):
        reset = MIDNIGHT + 0.25 * DAY
        ledger, _ = advance(None, [paced_row("team-2", 65.0, reset)], MIDNIGHT)
        ledger, _ = advance(ledger, [paced_row("team-2", 70.0, reset)], MIDNIGHT + 0.2 * DAY)

        ledger, pace = advance(ledger, [paced_row("team-2", 2.0, reset + 7 * DAY)], MIDNIGHT + 0.5 * DAY)

        fresh_week = ledger["accounts"]["team-2"][-1]
        assert (fresh_week["share"], pace.burned) == pytest.approx((100.0 * 0.75 / 7, 5.0 + 2.0))

    @staticmethod
    def _reset_early(rows=()):
        """A Codex week due to end today, reset early at 0.39 of the day and used 46 points since.
        Returns the ledger, the pace, and when the reset happened."""
        old_reset = MIDNIGHT + 0.6 * DAY
        reset_at = MIDNIGHT + 0.39 * DAY
        readings = [(0.3, 70.0, old_reset), (0.35, 71.0, old_reset)]
        readings += [(at, pct, reset_at + 7 * DAY) for at, pct in [(0.4, 0.0), (0.42, 9.0), (0.45, 44.0), (0.46, 46.0)]]
        ledger = None
        for at, pct, resets_at in readings:
            codex = {"label": "codex:team-1", "seven_day": pct, "seven_day_resets_at": resets_at, "stale": False}
            ledger, pace = advance(ledger, [codex, *rows], MIDNIGHT + at * DAY)
        return ledger, pace, reset_at

    def test_a_week_reset_early_counts_its_burn_from_the_reset(self):
        ledger, pace, reset_at = self._reset_early()

        fresh_week = ledger["accounts"]["codex:team-1"][-1]
        assert (fresh_week["from"], pace.burned) == pytest.approx((reset_at, 1.0 + 46.0), abs=1e-3)

    def test_a_week_reset_early_stops_leading_once_its_burn_passes_its_share(self):
        _, pace, _ = self._reset_early([paced_row("team-2", 40.0, MIDNIGHT + 3 * DAY)])

        assert min(pace.standing, key=pace.lead_order) == "team-2"

    def test_a_reset_time_that_moves_within_poll_jitter_is_the_same_week(self):
        reset = MIDNIGHT + 3 * DAY
        ledger, _ = advance(None, [paced_row("team-1", 70.0, reset)], MIDNIGHT)

        ledger, _ = advance(ledger, [paced_row("team-1", 69.0, reset + 1800)], MIDNIGHT + 0.1 * DAY)

        assert len(ledger["accounts"]["team-1"]) == 1

    def test_today_gets_the_part_of_whats_left_its_hours_of_work_are_worth(self):
        # MIDNIGHT is a Wednesday; the week ends the next Wednesday, so Saturday and Sunday are two of its seven days.
        demand = accounts.Demand(weekend=0.25)

        _, pace = accounts.advance_pacing(
            None, [paced_row("team-1", 30.0, MIDNIGHT + 7 * DAY)], MIDNIGHT, UTC_ZONE, 0.0, demand
        )

        assert pace.budget == pytest.approx(70.0 / 5.5)

    def test_a_night_hour_carries_the_weight_accounts_paced_night_gives_it(self):
        demand = accounts.Demand(night=0.0, night_from=0, night_to=12)

        _, pace = accounts.advance_pacing(
            None, [paced_row("team-1", 30.0, MIDNIGHT + 2.5 * DAY)], MIDNIGHT, UTC_ZONE, 0.0, demand
        )

        assert pace.budget == pytest.approx(70.0 * 12 / 24)

    def test_an_account_is_paced_to_run_out_the_lead_before_its_reset(self):
        _, pace = accounts.advance_pacing(
            None, [paced_row("team-1", 30.0, MIDNIGHT + 3 * DAY)], MIDNIGHT, UTC_ZONE, 0.0, lead_s=0.5 * DAY
        )

        assert pace.budget == pytest.approx(70.0 / 2.5)

    @pytest.mark.parametrize(("to_wall", "takes"), [([], False), (["team-1-codex"], True)], ids=["paced", "named-to-run-to-its-wall"])
    def test_a_paced_account_accounts_run_to_wall_names_by_its_board_name_takes_work_past_its_share(
        self, to_wall, takes
    ):
        row = {"label": "codex:team-1", "seven_day_resets_at": MIDNIGHT + 5 * DAY, "stale": False}
        ledger, _ = accounts.advance_pacing(None, [{**row, "seven_day": 30.0}], MIDNIGHT, UTC_ZONE, 0.0, to_wall=to_wall)

        _, pace = accounts.advance_pacing(
            ledger, [{**row, "seven_day": 60.0}], MIDNIGHT + 0.5 * DAY, UTC_ZONE, 0.0, to_wall=to_wall
        )

        assert pace.takes("codex:team-1") is takes

    def test_a_stale_figure_at_the_wall_still_counts_since_it_cannot_fall_before_the_reset(self):
        row = {"label": "codex:team-1", "seven_day": 100.0, "seven_day_resets_at": MIDNIGHT + 5 * DAY, "stale": True}

        _, pace = advance(None, [row], MIDNIGHT)

        assert (pace.problem, pace.takes("codex:team-1")) == (None, False)

    def test_pacing_first_read_mid_day_budgets_only_the_rest_of_the_day(self):
        _, pace = advance(
            None, [paced_row("team-1", 30.0, MIDNIGHT + 7 * DAY)], MIDNIGHT + 0.75 * DAY
        )

        assert pace.budget == pytest.approx(70.0 * 0.25 / 6.25)

    def test_burn_is_the_rise_in_weekly_use_since_the_day_was_first_read(self):
        ledger, _ = advance(None, [paced_row("team-1", 30.0, MIDNIGHT + 7 * DAY)], MIDNIGHT)

        _, pace = advance(
            ledger, [paced_row("team-1", 37.5, MIDNIGHT + 7 * DAY)], MIDNIGHT + 0.5 * DAY
        )

        assert pace.burned == pytest.approx(7.5)

    def test_a_ledger_from_another_day_starts_the_day_over(self):
        ledger, _ = advance(None, [paced_row("team-1", 30.0, MIDNIGHT + 7 * DAY)], MIDNIGHT)
        ledger, _ = advance(
            ledger, [paced_row("team-1", 40.0, MIDNIGHT + 7 * DAY)], MIDNIGHT + 0.9 * DAY
        )

        _, pace = advance(ledger, [paced_row("team-1", 40.0, MIDNIGHT + 7 * DAY)], MIDNIGHT + DAY)

        assert (pace.burned, pace.budget) == (0.0, pytest.approx(60.0 / 6))


class TestPacedRouting:
    """team-* paced on a UTC day; max-* is the machine's other account."""

    def _board(
        self, tmp_path, monkeypatch, resets, *, conf='ACCOUNTS_PACED="team-*"\n', ledger=None, codex=None, even=True
    ):
        codex = codex or {}
        monkeypatch.setattr(codex_accounts, "load_registry", lambda: {label: {} for label in codex})
        monkeypatch.setattr(codex_accounts, "load_usage", lambda: codex)
        monkeypatch.setattr(codex_accounts, "load_mode", lambda: {"mode": "auto"})
        labels = [key.split("@")[0] for key in resets]
        blobs = {
            "accounts": {
                label: {
                    "blob": _live_blob(label),
                    "email": f"{label}@x",
                    "org_uuid": f"org-{label}",
                }
                for label in labels
            }
        }
        monkeypatch.setattr(accounts, "CONF_PATH", tmp_path / "statusline.conf")
        accounts.CONF_PATH.write_text(conf)
        monkeypatch.setattr(accounts, "PACING_PATH", tmp_path / "pacing.json")
        monkeypatch.setattr(accounts, "PACING_LOCK_PATH", tmp_path / "pacing.lock")
        monkeypatch.setattr(accounts, "PACING_HISTORY_PATH", tmp_path / "pacing-history.jsonl")
        monkeypatch.setenv("STATUSLINE_TZ", "UTC")
        if ledger is not None:
            accounts.PACING_PATH.write_text(json.dumps(ledger))
        monkeypatch.setattr(accounts, "locked", lambda blocking=True: nullcontext())
        monkeypatch.setattr(accounts, "load_blobs", lambda: blobs)
        monkeypatch.setattr(accounts, "capture_live_to_blobs", lambda _blobs: None)
        monkeypatch.setattr(accounts, "sync_profile_credentials", lambda *_args, **_kwargs: set())
        monkeypatch.setattr(accounts, "load_mode", lambda: {"mode": "auto", "label": None})
        monkeypatch.setattr(accounts, "load_resets", lambda: resets)
        monkeypatch.setattr(accounts, "load_session_limits", lambda _now: {})
        monkeypatch.setattr(accounts, "load_session_leases", lambda *_args: [])
        monkeypatch.setattr(accounts, "verify_entry_auth", lambda *_args: "ok")
        monkeypatch.setattr(accounts, "ensure_native_profile", lambda label, _entry: tmp_path / label)
        monkeypatch.setattr(accounts, "excluded_labels", set)
        monkeypatch.delenv("ACCOUNTS_PIN", raising=False)
        if even:
            # Every hour weighs the same and no lead, so a share does not depend on the day the test runs.
            monkeypatch.setattr(accounts, "paced_demand", lambda: accounts.EVEN_DEMAND)
            monkeypatch.setattr(accounts, "paced_lead_s", lambda: 0.0)

    @staticmethod
    def _account(label, five_hour, seven_day, resets_in_days, *, seen_ago=0.0):
        now = time.time()
        reset = datetime.fromtimestamp(now + resets_in_days * DAY, tz=timezone.utc).isoformat()
        return {
            f"{label}@x|org-{label}": {
                "five_hour_pct": five_hour,
                "seven_day_pct": seven_day,
                "seven_day_reset": reset,
                "last_seen": now - seen_ago,
            }
        }

    @staticmethod
    def _codex(week, resets_in_days, *, seen_ago=0.0, error=None):
        """A Codex usage reading whose weekly window is the secondary one, under a 5-hour primary."""
        now = time.time()
        return {
            "fetched_at": now - seen_ago,
            **({"error": error} if error else {}),
            "rate_limits": {
                "primary": {"used_percent": 50.0, "window_duration_mins": 300, "resets_at": now + 3600},
                "secondary": {
                    "used_percent": week,
                    "window_duration_mins": codex_accounts.WEEK_MINUTES,
                    "resets_at": now + resets_in_days * DAY,
                },
            },
        }

    def _lead(self, capsys):
        accounts.cmd_lead(types.SimpleNamespace())
        return capsys.readouterr().out.strip()

    @staticmethod
    def _spent_today(windows, *, resets_in_days=3.0, day=None):
        """A ledger for today, or DAY: label -> (start_pct, share)."""
        return {
            "version": 1,
            "day": day or datetime.now(timezone.utc).date().isoformat(),
            "accounts": {
                label: [
                    {
                        # Half a day of burn behind it, so today's pace runs on to midnight at most
                        # three times what it has burned.
                        "from": time.time() - DAY / 2,
                        "start_pct": start,
                        "last_pct": start,
                        "resets_at": time.time() + resets_in_days * DAY,
                        "share": share,
                    }
                ]
                for label, (start, share) in windows.items()
            },
        }

    def test_a_new_session_goes_to_the_paced_account_whose_week_resets_soonest(
        self, tmp_path, monkeypatch
    ):
        self._board(
            tmp_path,
            monkeypatch,
            {**self._account("team-1", 26.0, 4.0, 6.7), **self._account("team-2", 0.0, 65.0, 0.8)},
        )

        assert accounts.select_profile()["label"] == "team-2"

    def test_paced_accounts_with_budget_left_come_before_the_route_order(
        self, tmp_path, monkeypatch
    ):
        self._board(
            tmp_path,
            monkeypatch,
            {**self._account("team-1", 30.0, 40.0, 3.0), **self._account("max-1", 0.0, 5.0, 3.0)},
            conf='ACCOUNTS_PACED="team-*"\nACCOUNTS_ROUTE_ORDER="max-*"\n',
        )

        assert accounts.select_profile()["label"] == "team-1"

    def test_a_team_account_takes_the_next_session_from_the_minute_its_window_reopens(self, tmp_path, monkeypatch, capsys):
        reopened = time.time() - 30
        resets = {
            **self._account("team-1", 100.0, 17.0, 6.0, seen_ago=120.0),
            **self._account("max-1", 0.0, 10.0, 3.0),
        }
        resets["team-1@x|org-team-1"]["five_hour_reset"] = datetime.fromtimestamp(reopened, tz=timezone.utc).isoformat()
        self._board(tmp_path, monkeypatch, resets)

        assert (self._lead(capsys), accounts.select_profile()["label"]) == ("claude team-1", "team-1")

    def test_a_paced_account_at_its_wall_never_leads_a_handoff(self, tmp_path, monkeypatch):
        self._board(
            tmp_path,
            monkeypatch,
            {
                **self._account("max-1", 95.0, 10.0, 3.0),
                **self._account("team-2", 5.0, accounts.SESSION_HARD_LIMIT_PCT, 0.5),
                **self._account("max-2", 5.0, 10.0, 3.0),
            },
        )

        assert accounts.handoff_target("max-1", require_fable=False) == "max-2"

    def test_a_walled_session_hands_off_to_a_paced_account_ahead_of_the_route_order(
        self, tmp_path, monkeypatch
    ):
        self._board(
            tmp_path,
            monkeypatch,
            {
                **self._account("max-1", 95.0, 10.0, 3.0),
                **self._account("team-1", 30.0, 30.0, 3.0),
                **self._account("max-2", 5.0, 5.0, 3.0),
            },
            conf='ACCOUNTS_PACED="team-*"\nACCOUNTS_ROUTE_ORDER="max-*"\n',
        )

        assert accounts.handoff_target(
            "max-1", require_fable=False, margin_pct=accounts.HANDOFF_MARGIN_PCT
        ) == "team-1"

    def test_a_paced_account_takes_work_past_the_weekly_ceiling_the_rest_stop_at(self, tmp_path, monkeypatch):
        self._board(
            tmp_path,
            monkeypatch,
            {
                **self._account("team-1", 5.0, accounts.SEVEN_DAY_CAP_PCT + 5.0, 0.5),
                **self._account("max-1", 50.0, 10.0, 3.0),
            },
        )

        assert accounts.select_profile()["label"] == "team-1"

    @pytest.mark.parametrize(("label", "takes_work"), [("max-1", True), ("max-2", False), ("max-3", False)])
    def test_only_the_account_accounts_run_to_wall_names_takes_work_past_the_weekly_ceiling(
        self, tmp_path, monkeypatch, label, takes_work
    ):
        self._board(
            tmp_path,
            monkeypatch,
            {
                **self._account("max-1", 5.0, 95.0, 3.0),
                **self._account("max-2", 5.0, 95.0, 3.0),
                **self._account("max-3", 5.0, 95.0, 3.0),
            },
            conf='ACCOUNTS_RUN_TO_WALL="max-1"\n',
        )
        rows = accounts.route_rows(accounts.load_blobs(), None, time.time())

        assert accounts.takes_general_work(next(row for row in rows if row["label"] == label)) is takes_work

    def test_paced_accounts_short_of_their_share_spread_by_five_hour_room_per_session(
        self, tmp_path, monkeypatch
    ):
        # Sessions placed between two polls move no figure, so the count of sessions already on an
        # account is what stops them all landing on the one with the most room at the last poll.
        self._board(
            tmp_path,
            monkeypatch,
            {**self._account("team-1", 30.0, 40.0, 3.0), **self._account("team-2", 40.0, 10.0, 5.0)},
        )
        monkeypatch.setattr(
            accounts, "load_session_leases", lambda *_args: [{"pid": pid, "label": "team-1"} for pid in range(10)]
        )

        assert accounts.select_profile()["label"] == "team-2"

    def test_the_session_being_placed_is_not_counted_on_its_own_account(self, tmp_path, monkeypatch):
        self._board(
            tmp_path,
            monkeypatch,
            {**self._account("team-1", 30.0, 40.0, 3.0), **self._account("team-2", 30.0, 10.0, 5.0)},
        )
        monkeypatch.setattr(accounts, "load_session_leases", lambda *_args: [{"pid": 4242, "label": "team-1"}])

        assert accounts.select_profile(lease_pid=4242)["label"] == "team-1"

    def test_the_pool_closes_once_every_account_has_used_its_own_share(self, tmp_path, monkeypatch):
        self._board(
            tmp_path,
            monkeypatch,
            {
                **self._account("team-1", 5.0, 4.0, 3.0),
                **self._account("team-2", 5.0, 70.0, 3.0),
                **self._account("max-1", 50.0, 50.0, 3.0),
            },
            ledger=self._spent_today({"team-1": (1.0, 3.0), "team-2": (60.0, 7.0)}),
        )

        assert accounts.select_profile()["label"] == "max-1"

    def test_an_account_past_its_own_share_takes_no_work_while_another_is_short_of_its_own(
        self, tmp_path, monkeypatch
    ):
        # team-1 is short of its share but past its five-hour ceiling; team-2 is past its own share,
        # so the work goes to max-1 rather than into team-2's later days.
        self._board(
            tmp_path,
            monkeypatch,
            {
                **self._account("team-1", 95.0, 4.0, 3.0),
                **self._account("team-2", 5.0, 66.0, 1.0),
                **self._account("max-1", 0.0, 5.0, 3.0),
            },
            ledger=self._spent_today({"team-1": (4.0, 8.0), "team-2": (60.0, 2.0)}),
        )

        assert accounts.select_profile()["label"] == "max-1"

    def test_with_no_other_account_a_spent_pool_routes_nowhere(self, tmp_path, monkeypatch):
        self._board(
            tmp_path,
            monkeypatch,
            self._account("team-1", 5.0, 40.0, 3.0),
            ledger=self._spent_today({"team-1": (30.0, 10.0)}),
        )

        assert accounts.select_profile() is None

    def test_a_spent_pool_still_gives_work_to_an_account_in_the_last_day_of_its_week(
        self, tmp_path, monkeypatch
    ):
        # team-2 has burned 95 points against its share of 10; team-1's week ends in half a day.
        ledger = self._spent_today({"team-1": (30.0, 10.0)}, resets_in_days=0.5)
        ledger["accounts"].update(self._spent_today({"team-2": (0.0, 10.0)}, resets_in_days=5.0)["accounts"])
        self._board(
            tmp_path,
            monkeypatch,
            {
                **self._account("team-1", 5.0, 40.0, 0.5),
                **self._account("team-2", 5.0, 95.0, 5.0),
                **self._account("max-1", 5.0, 10.0, 3.0),
            },
            ledger=ledger,
        )

        assert (accounts.pacing_today().takes("team-2"), accounts.select_profile()["label"]) == (False, "team-1")

    def test_the_drain_window_is_set_by_accounts_paced_drain_hours(self, tmp_path, monkeypatch):
        self._board(
            tmp_path,
            monkeypatch,
            self._account("team-1", 5.0, 40.0, 1.0),
            conf='ACCOUNTS_PACED="team-*"\nACCOUNTS_PACED_DRAIN_HOURS=12\n',
        )

        assert accounts.pacing_today().draining == frozenset()

    @pytest.mark.parametrize(
        ("conf", "demand", "lead_h"),
        [
            (
                "ACCOUNTS_PACED_WEEKEND=0.3\nACCOUNTS_PACED_NIGHT=0.5\nACCOUNTS_PACED_NIGHT_HOURS=22-7\nACCOUNTS_PACED_LEAD_HOURS=6\n",
                accounts.Demand(weekend=0.3, night=0.5, night_from=22, night_to=7),
                6.0,
            ),
            ("", accounts.Demand(weekend=0.05, night=0.15, night_from=2, night_to=10), 18.0),
        ],
        ids=["set", "measured-defaults"],
    )
    def test_the_demand_weights_and_the_lead_are_read_from_statusline_conf(self, tmp_path, monkeypatch, conf, demand, lead_h):
        self._board(tmp_path, monkeypatch, {}, conf='ACCOUNTS_PACED="team-*"\n' + conf, even=False)

        assert (accounts.paced_demand(), accounts.paced_lead_s()) == (demand, lead_h * 3600.0)

    def test_a_finished_days_ledger_is_kept_as_one_line_of_history(self, tmp_path, monkeypatch):
        yesterday = self._spent_today({"team-1": (30.0, 10.0)}, day="2026-11-17")
        self._board(tmp_path, monkeypatch, self._account("team-1", 5.0, 40.0, 3.0), ledger=yesterday)

        accounts.pacing_today()

        assert [json.loads(line) for line in accounts.PACING_HISTORY_PATH.read_text().splitlines()] == [yesterday]

    def test_a_spent_pool_takes_a_walled_sessions_work_when_no_other_account_can(
        self, tmp_path, monkeypatch
    ):
        self._board(
            tmp_path,
            monkeypatch,
            {**self._account("max-1", 95.0, 10.0, 3.0), **self._account("team-1", 5.0, 40.0, 3.0)},
            ledger=self._spent_today({"team-1": (30.0, 10.0)}),
        )

        target = accounts.handoff_target("max-1", require_fable=False, margin_pct=accounts.HANDOFF_MARGIN_PCT)

        assert target == "team-1"

    @pytest.mark.parametrize(("max_2_week", "placed"), [(76.0, "max-2"), (90.0, "team-1")], ids=["max-has-room", "max-at-its-ceiling"])
    def test_a_spent_pool_sends_new_work_to_max_until_no_max_account_can_take_it(
        self, tmp_path, monkeypatch, max_2_week, placed
    ):
        self._board(
            tmp_path,
            monkeypatch,
            {**self._account("team-1", 5.0, 40.0, 3.0), **self._account("max-2", 5.0, max_2_week, 3.0)},
            ledger=self._spent_today({"team-1": (30.0, 10.0)}),
        )

        assert accounts.select_profile()["label"] == placed

    def test_a_codex_share_left_over_does_not_hold_a_claude_session_off_a_spent_pool(self, tmp_path, monkeypatch):
        self._board(
            tmp_path,
            monkeypatch,
            {**self._account("team-1", 5.0, 40.0, 3.0), **self._account("max-1", 95.0, 10.0, 3.0)},
            ledger=self._spent_today({"team-1": (30.0, 10.0)}),
            codex={"team-1": self._codex(0.0, 6.0)},
        )

        assert accounts.select_profile()["label"] == "team-1"

    def test_a_spent_pool_stays_out_while_another_account_has_room(self, tmp_path, monkeypatch):
        self._board(
            tmp_path,
            monkeypatch,
            {
                **self._account("max-1", 95.0, 10.0, 3.0),
                **self._account("max-2", 5.0, 10.0, 3.0),
                **self._account("team-1", 5.0, 40.0, 3.0),
            },
            ledger=self._spent_today({"team-1": (30.0, 10.0)}),
        )

        target = accounts.handoff_target("max-1", require_fable=False, margin_pct=accounts.HANDOFF_MARGIN_PCT)

        assert target == "max-2"

    def test_a_session_held_for_a_spent_pool_wakes_at_local_midnight(self, tmp_path, monkeypatch):
        self._board(
            tmp_path,
            monkeypatch,
            self._account("team-1", 5.0, 40.0, 3.0),
            ledger=self._spent_today({"team-1": (30.0, 10.0)}),
        )
        midnight = datetime.combine(
            datetime.now(timezone.utc).date() + timedelta(days=1), datetime.min.time(), timezone.utc
        )

        assert accounts.next_routable_at() == midnight.timestamp()

    @pytest.mark.parametrize("bad", ["stale", "no reset"])
    def test_a_paced_account_with_no_fresh_weekly_figure_leaves_routing_as_if_unpaced(
        self, tmp_path, monkeypatch, bad
    ):
        team_2 = self._account("team-2", 5.0, 50.0, 3.0, seen_ago=4 * 3600 if bad == "stale" else 0)
        if bad == "no reset":
            team_2["team-2@x|org-team-2"]["seven_day_reset"] = None
        self._board(
            tmp_path,
            monkeypatch,
            {**self._account("team-1", 5.0, 40.0, 3.0), **team_2, **self._account("max-1", 50.0, 50.0, 3.0)},
            ledger=self._spent_today({"team-1": (30.0, 10.0)}),
        )

        assert accounts.select_profile()["label"] == "team-1"

    @staticmethod
    def _pace(standing, *, closed=False, draining=()):
        """A pace on today's UTC day over STANDING (key -> burned, share, resets_at), open or spent."""
        day_end = (time.time() // DAY + 1) * DAY
        if closed:
            standing = {key: (share, share, resets_at) for key, (_, share, resets_at) in standing.items()}
        budget = sum(share for _, share, _ in standing.values())
        burned = budget if closed else 0.0
        return accounts.Pace(
            frozenset(standing), budget, burned, day_end - DAY, day_end, standing=standing, draining=frozenset(draining)
        )

    def test_a_claude_and_a_codex_account_of_one_label_are_two_members_of_one_pool(
        self, tmp_path, monkeypatch
    ):
        self._board(
            tmp_path,
            monkeypatch,
            self._account("team-1", 5.0, 40.0, 3.0),
            codex={"team-1": self._codex(20.0, 5.0), "solo": self._codex(0.0, 1.0)},
        )
        day_left = 1.0 - (time.time() % DAY) / DAY

        pace = accounts.pacing_today()

        assert pace.budget == pytest.approx(60.0 * day_left / 3.0 + 80.0 * day_left / 5.0, rel=1e-3)

    def test_a_codex_account_is_due_its_share_only_as_far_as_three_hours_ahead(self):
        reset = MIDNIGHT + 3.5 * DAY
        rows = [paced_row("team-1", 30.0, reset), paced_row("codex:team-1", 30.0, reset)]
        ledger, _ = advance(None, rows, MIDNIGHT)
        nine = MIDNIGHT + 9 * 3600
        # Each share is 20 points; by noon half of it, 10, is due.
        burned = 30.0 + 0.6 * (70.0 / 3.5)
        rows = [paced_row("team-1", burned, reset), paced_row("codex:team-1", burned, reset)]

        _, pace = advance(ledger, rows, nine)

        assert (pace.short("team-1"), pace.short("codex:team-1")) == (True, False)

    def test_an_unstarted_codex_week_brings_todays_part_of_a_full_week_from_its_first_reading(self):
        first = MIDNIGHT + 0.25 * DAY
        later = first + 3 * 3600
        row = {"label": "codex:team-1", "seven_day": 0.0, "stale": False}
        ledger, _ = advance(None, [{**row, "seven_day_resets_at": first + 7 * DAY}], first)

        ledger, pace = advance(ledger, [{**row, "seven_day_resets_at": later + 7 * DAY}], later)

        assert pace.budget == pytest.approx(100.0 * 0.75 / 7)

    @pytest.mark.parametrize(
        ("reading", "stale"),
        [
            ({"seen_ago": 600}, False),
            ({"seen_ago": accounts.STALE_AFTER_S + 60}, True),
            ({"error": "Codex app-server did not return rate limits", "kept_ago": 600}, False),
            ({"error": "Codex app-server did not return rate limits"}, True),
        ],
        ids=["ten-minutes-old", "past-the-bound", "failed-poll-with-a-kept-figure", "failed-poll-with-none"],
    )
    def test_a_paced_codex_figure_counts_for_as_long_as_a_claude_ones_does(
        self, tmp_path, monkeypatch, reading, stale
    ):
        kept_ago = reading.pop("kept_ago", None)
        usage = self._codex(20.0, 4.0, **reading)
        if "error" in usage:
            del usage["rate_limits"]
        if kept_ago is not None:
            usage["last_good"] = {**self._codex(20.0, 4.0), "fetched_at": time.time() - kept_ago}
        self._board(tmp_path, monkeypatch, {}, codex={"team-1": usage})

        assert accounts.codex_paced_rows(["team-*"], time.time())[0]["stale"] is stale

    @pytest.mark.parametrize(
        ("week", "seen_ago", "takes_work"),
        [(20.0, 0.0, True), (20.0, 600, False), (100.0, 0.0, False)],
        ids=["fresh-with-room", "older-than-the-codex-router-reads", "at-its-wall"],
    )
    def test_a_paced_codex_account_takes_work_only_where_the_codex_router_would_route(
        self, tmp_path, monkeypatch, week, seen_ago, takes_work
    ):
        self._board(tmp_path, monkeypatch, {}, codex={"team-1": self._codex(week, 4.0, seen_ago=seen_ago)})

        assert accounts.codex_paced_rows(["team-*"], time.time())[0]["takes_work"] is takes_work

    def test_a_paced_codex_account_with_no_fresh_figure_is_named_as_the_board_names_it(self):
        row = {"label": "codex:team-1", "seven_day": 20.0, "seven_day_resets_at": MIDNIGHT + 3 * DAY, "stale": True}

        _, pace = advance(None, [row], MIDNIGHT)

        assert pace.problem == "no fresh weekly figure for team-1-codex"

    def test_a_paced_codex_account_that_needs_a_login_is_left_out_of_the_pool(
        self, tmp_path, monkeypatch
    ):
        login = {"fetched_at": time.time(), "error": codex_accounts.LOGIN_REQUIRED}
        self._board(tmp_path, monkeypatch, {}, codex={"team-1": login})

        assert accounts.codex_paced_rows(["team-*"], time.time()) == []

    @pytest.mark.parametrize(
        ("standing", "draining", "first"),
        [
            ({"team-1": (2.0, 4.0, 3), "codex:team-1": (0.0, 4.0, 7)}, (), "codex:team-1"),
            ({"team-1": (0.0, 4.0, 3), "codex:team-1": (0.0, 4.0, 7)}, (), "team-1"),
            ({"team-1": (25.0, 30.0, 1), "codex:team-1": (0.0, 4.0, 7)}, ("team-1",), "team-1"),
            ({"team-1": (0.0, 30.0, 1.5), "codex:team-1": (9.0, 10.0, 0.5)}, ("team-1", "codex:team-1"), "codex:team-1"),
            ({"team-1": (0.0, 0.0, 3), "codex:team-1": (3.0, 4.0, 7)}, (), "codex:team-1"),
        ],
        ids=[
            "furthest-behind-its-share",
            "a-tie-goes-to-the-soonest-reset",
            "a-draining-week-leads-however-much-of-its-share-is-burned",
            "two-draining-weeks-go-soonest-reset-first",
            "no-share-goes-last",
        ],
    )
    def test_the_paced_account_first_in_line_is_the_one_furthest_behind_its_share(self, standing, draining, first):
        # Resets are in days from now.
        standing = {key: (burned, share, time.time() + days * DAY) for key, (burned, share, days) in standing.items()}

        assert min(standing, key=self._pace(standing, draining=draining).lead_order) == first

    @pytest.mark.parametrize(
        ("five_hour", "takes_work", "first", "lead"),
        [
            (5.0, True, "codex:team-1", "codex team-1"),
            (5.0, True, "team-1", "claude team-1"),
            (95.0, True, "team-1", "codex team-1"),
            (5.0, False, "codex:team-1", "claude team-1"),
            (95.0, False, "team-1", None),
        ],
        ids=["codex-in-line", "claude-in-line", "claude-walled", "codex-cannot-take-work", "neither-can"],
    )
    def test_lead_takes_the_first_in_line_of_the_paced_accounts_that_can_take_work(
        self, monkeypatch, five_hour, takes_work, first, lead
    ):
        reset = time.time() + 3 * DAY
        pace = self._pace({"team-1": (0.0, 4.0, reset), "codex:team-1": (0.0, 4.0, reset)})
        monkeypatch.setattr(accounts.Pace, "lead_order", lambda _pace, key: (key != first,))
        claude_rows = [accounts_row("team-1", five_hour, seven_day=40.0)]
        codex_rows = [{"label": "codex:team-1", "takes_work": takes_work}]

        assert accounts.paced_lead(claude_rows, codex_rows, pace) == lead

    def test_a_spent_pool_leads_with_a_codex_account_that_is_draining(self):
        pace = self._pace({"codex:team-1": (4.0, 4.0, time.time() + DAY)}, closed=True, draining={"codex:team-1"})

        assert accounts.paced_lead([], [{"label": "codex:team-1", "takes_work": True}], pace) == "codex team-1"

    def test_a_spent_pool_has_no_paced_lead(self):
        pace = self._pace({"codex:team-1": (4.0, 4.0, time.time() + 3 * DAY)}, closed=True)

        assert accounts.paced_lead([], [{"label": "codex:team-1", "takes_work": True}], pace) is None

    def test_a_new_session_goes_to_the_paced_account_first_in_the_paces_line(self, tmp_path, monkeypatch):
        self._board(
            tmp_path,
            monkeypatch,
            {**self._account("team-1", 5.0, 33.0, 1.0), **self._account("team-2", 5.0, 61.0, 3.0)},
        )
        monkeypatch.setattr(accounts.Pace, "lead_order", lambda _pace, key: (key != "team-2",))

        assert accounts.select_profile()["label"] == "team-2"

    @pytest.mark.parametrize(
        ("paced", "max_1", "mode", "pool", "lead"),
        [
            ("codex team-1", (10.0, 10.0), "auto", None, "codex team-1"),
            (None, (10.0, 10.0), "auto", None, "claude max-1"),
            (None, (100.0, 10.0), "set", None, "codex team-1"),
            (None, (100.0, 10.0), "auto", "spent", "none"),
        ],
        ids=["the-paced-lead", "else-claude-with-room", "else-codex-with-room", "never-a-paced-out-codex"],
    )
    def test_lead_falls_from_the_paced_lead_to_claude_to_codex(
        self, tmp_path, monkeypatch, capsys, paced, max_1, mode, pool, lead
    ):
        self._board(tmp_path, monkeypatch, self._account("max-1", *max_1, 3.0), conf="", codex={"team-1": self._codex(0.0, 6.0)})
        pace = pool and self._pace({"codex:team-1": (4.0, 4.0, time.time() + 3 * DAY)}, closed=True)
        monkeypatch.setattr(accounts, "pacing_today", lambda rows=None, now=None: pace)
        monkeypatch.setattr(accounts, "paced_lead", lambda *_args: paced)
        monkeypatch.setattr(accounts, "load_mode", lambda: {"mode": mode, "label": "max-1" if mode == "set" else None})

        assert self._lead(capsys) == lead

    @pytest.mark.parametrize(
        ("prefer", "max_1", "codex_week", "paced", "lead"),
        [
            ("codex", (10.0, 10.0), 0.0, False, "codex team-1"),
            ("codex", (10.0, 10.0), 100.0, False, "claude max-1"),
            ("claude", (10.0, 10.0), 0.0, True, "claude max-1"),
            ("claude", (100.0, 10.0), 0.0, False, "codex team-1"),
        ],
        ids=["codex-first", "codex-walled-goes-to-claude", "claude-first", "claude-walled-goes-to-codex"],
    )
    def test_the_preference_names_which_kind_leads(
        self, tmp_path, monkeypatch, capsys, prefer, max_1, codex_week, paced, lead
    ):
        self._board(
            tmp_path,
            monkeypatch,
            self._account("max-1", *max_1, 3.0),
            conf=f'ACCOUNTS_PACED="team-*"\nACCOUNTS_PREFER={prefer}\n',
            codex={"team-1": self._codex(codex_week, 6.0)},
        )
        pace = paced and self._pace({"codex:team-1": (0.0, 4.0, time.time() + 3 * DAY)})
        monkeypatch.setattr(accounts, "pacing_today", lambda rows=None, now=None: pace or None)

        assert self._lead(capsys) == lead

    @pytest.mark.parametrize(
        ("conf", "kind", "written", "printed"),
        [
            ("ACCOUNTS_PINS=0\nACCOUNTS_PREFER=claude\n", "codex", "ACCOUNTS_PINS=0\nACCOUNTS_PREFER=codex\n", "prefer: codex\n"),
            ("ACCOUNTS_PINS=0", "claude", "ACCOUNTS_PINS=0\nACCOUNTS_PREFER=claude\n", "prefer: claude\n"),
            ("ACCOUNTS_PREFER=Codex\n", None, "ACCOUNTS_PREFER=Codex\n", "prefer: auto\n"),
        ],
        ids=["replaces-the-line", "appends-the-line", "bare-reads-an-unknown-value-as-auto"],
    )
    def test_prefer_writes_the_conf_and_prints_what_it_reads_back(self, tmp_path, monkeypatch, capsys, conf, kind, written, printed):
        monkeypatch.setattr(accounts, "CONF_PATH", tmp_path / "statusline.conf")
        accounts.CONF_PATH.write_text(conf)
        monkeypatch.setattr(accounts, "retire_legacy_route_agent", lambda: None)

        accounts.main(["prefer"] + ([kind] if kind else []))

        assert (accounts.CONF_PATH.read_text(), capsys.readouterr().out) == (written, printed)

    @pytest.mark.parametrize(("codex_week", "lead"), [(1.0, "codex team-1"), (10.0, "claude team-1")], ids=["short-of-its-share", "past-its-share"])
    def test_codex_first_sends_new_work_to_codex_only_while_it_is_short_of_its_own_share(
        self, tmp_path, monkeypatch, capsys, codex_week, lead
    ):
        self._board(
            tmp_path,
            monkeypatch,
            self._account("team-1", 5.0, 10.0, 3.0),
            conf='ACCOUNTS_PACED="team-*"\nACCOUNTS_PREFER=codex\n',
            ledger=self._spent_today({"codex:team-1": (0.0, 4.0)}, resets_in_days=6.0),
            codex={"team-1": self._codex(codex_week, 6.0)},
        )

        assert self._lead(capsys) == lead

    def test_status_flags_a_paced_account_that_runs_to_its_wall(self, tmp_path, monkeypatch, capsys):
        self._board(tmp_path, monkeypatch, self._account("team-1", 5.0, 40.0, 3.0))
        pace = dataclasses.replace(
            self._pace({"team-1": (9.0, 4.0, time.time() + 3 * DAY)}, draining=["team-1"]), to_wall=frozenset({"team-1"})
        )
        monkeypatch.setattr(accounts, "pacing_today", lambda rows=None, now=None: pace)

        accounts.cmd_status(types.SimpleNamespace())

        assert "team-1       5h    5%  7d   40%  fable     —  [paced, runs to its wall]" in capsys.readouterr().out

    def test_codex_first_takes_the_paced_codex_account_first_in_line(self, tmp_path, monkeypatch, capsys):
        self._board(
            tmp_path,
            monkeypatch,
            self._account("max-1", 10.0, 10.0, 3.0),
            conf='ACCOUNTS_PACED="team-*"\nACCOUNTS_PREFER=codex\n',
            codex={"team-1": self._codex(0.0, 6.0), "team-2": self._codex(40.0, 6.0)},
        )
        reset = time.time() + 3 * DAY
        pace = self._pace({"codex:team-1": (2.0, 4.0, reset), "codex:team-2": (0.0, 4.0, reset)})
        monkeypatch.setattr(accounts, "pacing_today", lambda rows=None, now=None: pace)

        assert self._lead(capsys) == "codex team-2"

    @pytest.mark.parametrize(
        ("burned", "fallback", "flag"),
        [
            (0.0, False, "  [paced]"),
            (4.0, False, "  [paced, out for today]"),
            (4.0, True, "  [paced, out for today]"),
            (3.0, False, "  [paced, ahead of today's pace]"),
        ],
        ids=["open", "spent", "spent-while-the-claude-accounts-fall-back", "ahead-of-its-pace"],
    )
    def test_status_lists_a_paced_codex_account_by_its_board_name(
        self, tmp_path, monkeypatch, capsys, burned, fallback, flag
    ):
        self._board(tmp_path, monkeypatch, self._account("team-1", 5.0, 40.0, 3.0))
        reset = time.time() + 3 * DAY
        pace = dataclasses.replace(
            self._pace({"team-1": (0.0, 4.0, reset), "codex:team-1": (burned, 4.0, reset)}),
            fallback=fallback,
            due={"codex:team-1": 2.0},
        )
        codex_row = {"label": "codex:team-1", "seven_day": 20.0, "seven_day_resets_at": reset, "stale": False, "takes_work": True}
        monkeypatch.setattr(accounts, "pacing_today", lambda rows=None, now=None: pace)
        monkeypatch.setattr(accounts, "codex_paced_rows", lambda *_args: [codex_row])

        accounts.cmd_status(types.SimpleNamespace())

        assert f"   team-1-codex 5h     —  7d   20%  fable     —{flag}\n" in capsys.readouterr().out

    def test_an_unreadable_ledger_is_kept_aside_and_the_day_counts_from_now(
        self, tmp_path, monkeypatch
    ):
        self._board(tmp_path, monkeypatch, self._account("team-1", 5.0, 40.0, 3.0))
        accounts.PACING_PATH.write_text("{")

        pace = accounts.pacing_today()

        assert (pace.problem, pace.burned) == (None, 0.0)
        assert [p.read_text() for p in tmp_path.glob("pacing.json.corrupt.*")] == ["{"]

    def test_the_days_snapshot_is_read_back_from_disk(self, tmp_path, monkeypatch):
        resets = self._account("team-1", 5.0, 40.0, 3.0)
        self._board(tmp_path, monkeypatch, resets)
        accounts.pacing_today()
        resets["team-1@x|org-team-1"]["seven_day_pct"] = 43.0

        assert accounts.pacing_today().burned == pytest.approx(3.0)

    def test_status_says_todays_budget_and_burn(self, tmp_path, monkeypatch, capsys):
        self._board(
            tmp_path,
            monkeypatch,
            self._account("team-1", 5.0, 33.0, 3.0),
            ledger=self._spent_today({"team-1": (30.0, 10.0)}),
        )

        accounts.cmd_status(types.SimpleNamespace())

        assert (
            "paced: team-* — first, each while short of its share of today, paced to run out at its own reset;"
            " today's budget 10.0 points, 3.0 burned, 7.0 left"
        ) in capsys.readouterr().out

    def test_status_names_the_account_being_drained(self, tmp_path, monkeypatch, capsys):
        self._board(tmp_path, monkeypatch, self._account("team-1", 5.0, 33.0, 1.0))

        accounts.cmd_status(types.SimpleNamespace())

        out = capsys.readouterr().out
        assert ("own reset; draining team-1; today's budget" in out, "[paced, draining]" in out) == (True, True)

    def test_status_says_a_spent_pool_is_taking_work_because_nothing_else_can(self, tmp_path, monkeypatch, capsys):
        self._board(
            tmp_path,
            monkeypatch,
            {**self._account("max-1", 95.0, 10.0, 3.0), **self._account("team-1", 5.0, 40.0, 3.0)},
            ledger=self._spent_today({"team-1": (30.0, 10.0)}),
        )

        accounts.cmd_status(types.SimpleNamespace())

        out = capsys.readouterr().out
        assert (
            "no other account can take a Claude session, so each takes work past its share of today until"
            " one can (today's budget 10.0 points, 10.0 burned)" in out,
            "[paced, past today's share]" in out,
        ) == (True, True)

    def test_status_says_when_a_spent_pool_takes_work_again(self, tmp_path, monkeypatch, capsys):
        self._board(
            tmp_path,
            monkeypatch,
            self._account("team-1", 5.0, 40.0, 3.0),
            ledger=self._spent_today({"team-1": (30.0, 10.0)}),
        )
        tomorrow = (datetime.now(timezone.utc) + timedelta(days=1)).strftime("%a")

        accounts.cmd_status(types.SimpleNamespace())

        out = capsys.readouterr().out
        assert (
            "paced: team-* — each has used its share of today (today's budget 10.0 points,"
            f" 10.0 burned); new work goes to the other accounts until {tomorrow} 12:00am UTC"
        ) in out
        assert "general: (none free)" in out

    def test_status_says_loudly_when_it_is_not_pacing(self, tmp_path, monkeypatch, capsys):
        self._board(tmp_path, monkeypatch, self._account("team-1", 5.0, 40.0, 3.0, seen_ago=4 * 3600))

        accounts.cmd_status(types.SimpleNamespace())

        assert (
            "paced: team-* — NOT PACING, no fresh weekly figure for team-1; routing as if unpaced"
        ) in capsys.readouterr().out

    def test_with_pacing_unset_status_prints_what_it_always_printed(
        self, tmp_path, monkeypatch, capsys
    ):
        resets = {**self._account("team-1", 26.0, 4.0, 6.7), **self._account("team-2", 0.0, 65.0, 0.8)}
        self._board(
            tmp_path,
            monkeypatch,
            resets,
            conf='ACCOUNTS_ROUTE_ORDER="max-*"\nACCOUNTS_PREFER=codex\n',
            codex={"team-1": self._codex(20.0, 4.0)},
        )

        accounts.cmd_status(types.SimpleNamespace())

        assert capsys.readouterr().out == (
            "mode: AUTO   prefer: codex   general: team-1   fable: (none free)\n"
            "order: max-* → rest, most room per live session first within each\n"
            "   team-1       5h   26%  7d    4%  fable     —\n"
            "   team-2       5h    0%  7d   65%  fable     —\n"
        )

    def test_with_pacing_unset_the_board_snapshot_carries_no_pacing(self, tmp_path, monkeypatch):
        self._board(tmp_path, monkeypatch, self._account("team-1", 5.0, 40.0, 3.0), conf="")
        monkeypatch.setattr(accounts, "SNAPSHOT_PATH", tmp_path / "snapshot.json")

        snapshot = accounts.write_statusline_snapshot(accounts.load_blobs(), error=None)

        assert "pacing" not in snapshot and not accounts.PACING_PATH.exists()

    def test_the_board_snapshot_says_which_paced_accounts_can_take_work(self, tmp_path, monkeypatch):
        resets = {**self._account("team-1", 5.0, 40.0, 3.0), **self._account("team-2", 85.0, 40.0, 3.0)}
        self._board(tmp_path, monkeypatch, resets, codex={"team-1": self._codex(20.0, 3.0)})
        monkeypatch.setattr(accounts, "SNAPSHOT_PATH", tmp_path / "snapshot.json")

        snapshot = accounts.write_statusline_snapshot(accounts.load_blobs(), error=None)

        assert snapshot["pacing"]["takes_work"] == {"team-1": True, "team-2": False, "team-1-codex": True}

    def test_the_board_snapshot_carries_each_paced_accounts_share_of_today(self, tmp_path, monkeypatch):
        self._board(
            tmp_path, monkeypatch, self._account("team-1", 5.0, 40.0, 3.0), ledger=self._spent_today({"team-1": (36.0, 10.0)})
        )
        monkeypatch.setattr(accounts, "SNAPSHOT_PATH", tmp_path / "snapshot.json")
        snapshot = accounts.write_statusline_snapshot(accounts.load_blobs(), error=None)

        assert snapshot["pacing"]["shares"] == {"team-1": {"burned": 4.0, "share": 10.0}}

    def test_a_spent_pool_can_give_none_of_its_accounts_work(self, tmp_path, monkeypatch):
        self._board(tmp_path, monkeypatch, self._account("team-1", 5.0, 40.0, 3.0), codex={"team-1": self._codex(20.0, 3.0)})
        reset = time.time() + 3 * DAY
        pace = self._pace({"team-1": (4.0, 4.0, reset), "codex:team-1": (0.0, 4.0, reset)}, closed=True)
        rows = accounts.route_rows(accounts.load_blobs(), None, time.time())

        assert accounts.paced_takes_work(rows, pace, time.time()) == {"team-1": False, "team-1-codex": False}

    def test_a_spent_pool_gives_a_draining_codex_account_work_on_the_board(self, tmp_path, monkeypatch):
        self._board(tmp_path, monkeypatch, self._account("team-1", 5.0, 40.0, 3.0), codex={"team-1": self._codex(20.0, 1.0)})
        reset = time.time() + 3 * DAY
        pace = self._pace(
            {"team-1": (4.0, 4.0, reset), "codex:team-1": (0.0, 4.0, reset)}, closed=True, draining={"codex:team-1"}
        )
        rows = accounts.route_rows(accounts.load_blobs(), None, time.time())

        assert accounts.paced_takes_work(rows, pace, time.time()) == {"team-1": False, "team-1-codex": True}

    def test_a_spent_pool_with_nothing_else_to_run_on_lifts_only_its_claude_accounts(self, tmp_path, monkeypatch):
        self._board(tmp_path, monkeypatch, self._account("team-1", 5.0, 40.0, 3.0), codex={"team-1": self._codex(20.0, 3.0)})
        reset = time.time() + 3 * DAY
        spent = self._pace({"team-1": (4.0, 4.0, reset), "codex:team-1": (0.0, 4.0, reset)}, closed=True)
        rows = accounts.route_rows(accounts.load_blobs(), None, time.time())

        takes_work = accounts.paced_takes_work(rows, dataclasses.replace(spent, fallback=True), time.time())

        assert takes_work == {"team-1": True, "team-1-codex": False}

    def test_a_pace_with_a_problem_says_nothing_of_its_accounts(self, tmp_path, monkeypatch):
        self._board(tmp_path, monkeypatch, self._account("team-1", 5.0, 40.0, 3.0))
        pace = dataclasses.replace(self._pace({"team-1": (0.0, 4.0, time.time() + 3 * DAY)}), problem="no fresh weekly figure")
        rows = accounts.route_rows(accounts.load_blobs(), None, time.time())

        assert accounts.paced_takes_work(rows, pace, time.time()) == {}


class TestProfileNearWall:
    def _wire(self, monkeypatch, rows):
        monkeypatch.setattr(accounts, "load_blobs", lambda: {"accounts": {}})
        monkeypatch.setattr(accounts, "route_rows", lambda *_args: rows)

    def test_fires_at_the_departure_threshold(self, monkeypatch):
        self._wire(
            monkeypatch,
            [accounts_row("current", accounts.DEPART_PCT, seven_day=10.0)],
        )

        assert accounts.profile_near_wall("current") is True

    def test_quiet_below_the_threshold(self, monkeypatch):
        self._wire(
            monkeypatch,
            [accounts_row("current", accounts.DEPART_PCT - 0.1, seven_day=10.0)],
        )

        assert accounts.profile_near_wall("current") is False

    def test_the_weekly_axis_can_trigger_it(self, monkeypatch):
        self._wire(
            monkeypatch,
            [accounts_row("current", 5.0, seven_day=accounts.DEPART_PCT)],
        )

        assert accounts.profile_near_wall("current") is True

    def test_a_stale_row_never_triggers_it(self, monkeypatch):
        self._wire(
            monkeypatch,
            [accounts_row("current", 99.0, seven_day=99.0, stale=True)],
        )

        assert accounts.profile_near_wall("current") is False

    def test_an_account_that_runs_to_its_wall_keeps_its_session_past_the_weekly_threshold(self, monkeypatch):
        row = accounts_row("current", 5.0, seven_day=accounts.DEPART_PCT + 5.0)
        self._wire(monkeypatch, [{**row, "seven_day_cap": accounts.SESSION_HARD_LIMIT_PCT}])

        assert accounts.profile_near_wall("current") is False

    def test_holds_where_the_account_is_merely_unfit_to_receive(self, monkeypatch):
        # RATE_CAP_PCT means "don't send new sessions here", not "abandon ship".
        # Departure is the stricter condition, so the band between them stays put.
        self._wire(monkeypatch, [accounts_row("current", 85.0, seven_day=10.0)])

        assert accounts.profile_general_exhausted("current") is True
        assert accounts.profile_near_wall("current") is False


class TestConfirmStaleCandidate:
    """One request resolves the stale row that left selection with no candidate."""

    def _wire(self, monkeypatch, tmp_path, rows, *, usage=USAGE_OK):
        monkeypatch.setattr(
            accounts, "CONFIRM_POLL_LOCK_PATH", tmp_path / "confirm-poll.lock"
        )
        monkeypatch.setattr(
            accounts,
            "load_blobs",
            lambda: {
                "accounts": {
                    row["label"]: {
                        "blob": "blob",
                        "email": f"{row['label']}@x",
                        "org_uuid": f"org-{row['label']}",
                    }
                    for row in rows
                }
            },
        )
        monkeypatch.setattr(accounts, "route_rows", lambda *_args: rows)
        monkeypatch.setattr(accounts, "profile_live_blob", lambda _label: "blob")
        monkeypatch.setattr(accounts, "blob_access_expiry", lambda _blob: None)
        monkeypatch.setattr(accounts, "blob_access_token", lambda _blob: "token")
        merged = {}
        monkeypatch.setattr(accounts, "merge_reset_rows", merged.update)
        calls = []
        monkeypatch.setattr(
            accounts,
            "fetch_usage",
            lambda _token, timeout=None: (calls.append(timeout), usage)[1],
        )
        return calls, merged

    def test_confirms_the_stale_row_and_writes_the_board(self, monkeypatch, tmp_path):
        calls, merged = self._wire(
            monkeypatch, tmp_path, [accounts_row("idle", 99.0, stale=True)]
        )

        assert accounts.confirm_stale_candidate(excludes=set(), require_fable=False)
        assert len(calls) == 1
        assert merged

    def test_spends_no_request_when_nothing_is_stale(self, monkeypatch, tmp_path):
        calls, _ = self._wire(
            monkeypatch, tmp_path, [accounts_row("fresh", 10.0)]
        )

        assert not accounts.confirm_stale_candidate(excludes=set(), require_fable=False)
        assert calls == []

    def test_skips_a_stale_row_the_caller_excluded(self, monkeypatch, tmp_path):
        calls, _ = self._wire(
            monkeypatch, tmp_path, [accounts_row("idle", 99.0, stale=True)]
        )

        assert not accounts.confirm_stale_candidate(
            excludes={"idle"}, require_fable=False
        )
        assert calls == []

    def test_cooldown_blocks_a_second_confirm(self, monkeypatch, tmp_path):
        calls, _ = self._wire(
            monkeypatch, tmp_path, [accounts_row("idle", 99.0, stale=True)]
        )

        assert accounts.confirm_stale_candidate(excludes=set(), require_fable=False)
        assert not accounts.confirm_stale_candidate(excludes=set(), require_fable=False)
        assert len(calls) == 1

    def test_another_holder_of_the_lock_is_not_waited_on(self, monkeypatch, tmp_path):
        calls, _ = self._wire(
            monkeypatch, tmp_path, [accounts_row("idle", 99.0, stale=True)]
        )
        lock = tmp_path / "confirm-poll.lock"
        lock.touch()
        with open(lock, "a+") as held:
            accounts.fcntl.flock(held, accounts.fcntl.LOCK_EX | accounts.fcntl.LOCK_NB)

            assert not accounts.confirm_stale_candidate(
                excludes=set(), require_fable=False
            )
            assert calls == []

    def test_a_failed_request_changes_nothing(self, monkeypatch, tmp_path):
        _, merged = self._wire(
            monkeypatch,
            tmp_path,
            [accounts_row("idle", 99.0, stale=True)],
            usage=None,
        )

        assert not accounts.confirm_stale_candidate(excludes=set(), require_fable=False)
        assert merged == {}

    def test_the_request_carries_a_short_timeout(self, monkeypatch, tmp_path):
        calls, _ = self._wire(
            monkeypatch, tmp_path, [accounts_row("idle", 99.0, stale=True)]
        )

        accounts.confirm_stale_candidate(excludes=set(), require_fable=False)

        assert calls == [accounts.CONFIRM_POLL_TIMEOUT_S]

    def test_refreshes_an_expired_candidate_before_polling(self, monkeypatch, tmp_path):
        calls, _ = self._wire(
            monkeypatch, tmp_path, [accounts_row("idle", 10.0, stale=True)]
        )
        live = {"blob": "expired"}
        refreshed = []

        def refresh(labels=None):
            refreshed.append(labels)
            live["blob"] = "fresh"
            return 1

        monkeypatch.setattr(accounts, "profile_live_blob", lambda _label: live["blob"])
        monkeypatch.setattr(
            accounts,
            "blob_access_expiry",
            lambda blob: 1 if blob == "expired" else None,
        )
        monkeypatch.setattr(
            accounts,
            "blob_access_token",
            lambda blob: "fresh-token" if blob == "fresh" else None,
        )
        monkeypatch.setattr(
            accounts,
            "fetch_profile",
            lambda token: (
                {
                    "account": {"email": "idle@x"},
                    "organization": {"uuid": "org-idle"},
                }
                if token == "fresh-token"
                else None
            ),
        )
        monkeypatch.setattr(
            accounts,
            "refresh_dormant_profiles",
            refresh,
        )

        assert accounts.confirm_stale_candidate(excludes=set(), require_fable=False)
        assert refreshed == [{"idle"}]
        assert len(calls) == 1

    def test_stops_if_the_candidate_disappears_during_refresh(
        self,
        monkeypatch,
        tmp_path,
    ):
        calls, merged = self._wire(
            monkeypatch, tmp_path, [accounts_row("idle", 10.0, stale=True)]
        )
        blob_sets = iter(
            [
                {
                    "accounts": {
                        "idle": {
                            "blob": "expired",
                            "email": "idle@x",
                            "org_uuid": "org-idle",
                        }
                    }
                },
                {"accounts": {}},
            ]
        )
        live_blobs = iter(["expired", "fresh"])
        monkeypatch.setattr(accounts, "load_blobs", lambda: next(blob_sets))
        monkeypatch.setattr(accounts, "profile_live_blob", lambda _label: next(live_blobs))
        monkeypatch.setattr(
            accounts,
            "blob_access_expiry",
            lambda blob: 1 if blob == "expired" else None,
        )
        monkeypatch.setattr(accounts, "refresh_dormant_profiles", lambda _labels: 1)

        assert not accounts.confirm_stale_candidate(excludes=set(), require_fable=False)
        assert calls == []
        assert merged == {}

    def test_stops_if_the_refreshed_candidate_changed_identity(
        self,
        monkeypatch,
        tmp_path,
    ):
        calls, merged = self._wire(
            monkeypatch, tmp_path, [accounts_row("idle", 10.0, stale=True)]
        )
        live = {"blob": "expired"}

        def refresh(_labels):
            live["blob"] = "fresh"
            return 1

        monkeypatch.setattr(accounts, "profile_live_blob", lambda _label: live["blob"])
        monkeypatch.setattr(
            accounts,
            "blob_access_expiry",
            lambda blob: 1 if blob == "expired" else None,
        )
        monkeypatch.setattr(accounts, "blob_access_token", lambda _blob: "wrong-token")
        monkeypatch.setattr(
            accounts,
            "fetch_profile",
            lambda _token: {
                "account": {"email": "other@x"},
                "organization": {"uuid": "org-other"},
            },
        )
        monkeypatch.setattr(accounts, "refresh_dormant_profiles", refresh)

        assert not accounts.confirm_stale_candidate(excludes=set(), require_fable=False)
        assert calls == []
        assert merged == {}


class TestSelectProfileRetriesAfterConfirm:
    def _wire(self, monkeypatch, results):
        seen = iter(results)
        monkeypatch.setattr(
            accounts, "_select_profile_once", lambda **_kwargs: next(seen)
        )
        confirms = []
        monkeypatch.setattr(
            accounts,
            "confirm_stale_candidate",
            lambda **kwargs: (confirms.append(kwargs), True)[1],
        )
        monkeypatch.setattr(accounts, "excluded_labels", set)
        return confirms

    def test_first_pass_success_never_touches_the_network(self, monkeypatch):
        confirms = self._wire(monkeypatch, [{"label": "fresh"}])

        assert accounts.select_profile()["label"] == "fresh"
        assert confirms == []

    def test_retries_once_after_a_confirm(self, monkeypatch):
        confirms = self._wire(monkeypatch, [None, {"label": "idle"}])

        assert accounts.select_profile()["label"] == "idle"
        assert len(confirms) == 1

    def test_a_forced_label_is_authoritative_and_skips_the_confirm(self, monkeypatch):
        confirms = self._wire(monkeypatch, [None])

        assert accounts.select_profile(force_label="pinned") is None
        assert confirms == []

    def test_avoided_labels_are_not_confirmed(self, monkeypatch):
        confirms = self._wire(monkeypatch, [None, {"label": "other"}])

        accounts.select_profile(avoid_labels={"spent"})

        assert confirms[0]["excludes"] == {"spent"}


class TestMergeTokenVaults:
    def test_union(self):
        a = {"tokens": {"gmail": {"token": "g", "minted_at": 1}}}
        b = {"tokens": {"ymail": {"token": "y", "minted_at": 2}}}
        assert set(accounts.merge_token_vaults(a, b)["tokens"]) == {"gmail", "ymail"}

    def test_newer_mint_wins(self):
        a = {"tokens": {"gmail": {"token": "old", "minted_at": 1}}}
        b = {"tokens": {"gmail": {"token": "new", "minted_at": 9}}}
        assert accounts.merge_token_vaults(a, b)["tokens"]["gmail"]["token"] == "new"
        assert accounts.merge_token_vaults(b, a)["tokens"]["gmail"]["token"] == "new"

    def test_empty_sides(self):
        assert accounts.merge_token_vaults({}, {})["tokens"] == {}


class TestTokenVault:
    def test_round_trip_and_perms(self, tmp_path, monkeypatch):
        monkeypatch.setattr(accounts, "TOKEN_VAULT_PATH", tmp_path / "sub" / "vault.json")
        vault = {"version": 1, "tokens": {"x": {"token": "sk-ant-t", "expires_at": 2}}}
        accounts.save_token_vault(vault)
        assert accounts.load_token_vault() == vault
        assert (accounts.TOKEN_VAULT_PATH.stat().st_mode & 0o777) == 0o600
        assert (accounts.TOKEN_VAULT_PATH.parent.stat().st_mode & 0o777) == 0o700

    def test_missing_file_empty(self, tmp_path, monkeypatch):
        monkeypatch.setattr(accounts, "TOKEN_VAULT_PATH", tmp_path / "none.json")
        assert accounts.load_token_vault() == {"version": 1, "tokens": {}}


class TestAccountEligibility:
    NOW = 2_000_000_000.0

    def _blob(self, atok, rt_exp_ms):
        return json.dumps({"claudeAiOauth": {"accessToken": atok, "refreshToken": "r",
                                             "refreshTokenExpiresAt": rt_exp_ms}})

    def test_blob_expired_by_refresh_expiry(self):
        assert accounts.blob_expired(self._blob("a", 1_000_000_000_000), self.NOW) is True   # 2001, past
        assert accounts.blob_expired(self._blob("a", 3_000_000_000_000), self.NOW) is False  # 2065, future
        assert accounts.blob_expired('{"claudeAiOauth":{}}', self.NOW) is True    # no refresh token at all
        assert accounts.blob_expired("", self.NOW) is True                        # unparseable
        # regression: cc's rotation rewrites omit refreshTokenExpiresAt — alive, not dead
        rotation = json.dumps({"claudeAiOauth": {"accessToken": "a", "refreshToken": "r"}})
        assert accounts.blob_expired(rotation, self.NOW) is False

    def test_rate_eligible_needs_both_windows(self):
        assert accounts._rate_eligible(50.0, 50.0) is True
        assert accounts._rate_eligible(96.0, 50.0) is False   # 5h capped
        assert accounts._rate_eligible(50.0, 96.0) is False   # weekly capped
        assert accounts._rate_eligible(None, 50.0) is False   # unknown 5h
        assert accounts._rate_eligible(50.0, None) is False   # unknown weekly

    def test_route_rows_sorts_by_binding_window(self, monkeypatch):
        # A is freshest on 5h but nearly weekly-walled — its real runway is 6%.
        # Best-first must mean the binding window (worst axis), not the 5h axis.
        monkeypatch.setattr(accounts, "load_resets", lambda: {
            "a@x|o1": {"five_hour_pct": 9.0, "seven_day_pct": 94.0},
            "b@x|o2": {"five_hour_pct": 13.0, "seven_day_pct": 20.0},
        })
        blobs = {"accounts": {
            "A": {"blob": _live_blob("a"), "email": "a@x", "org_uuid": "o1"},
            "B": {"blob": _live_blob("b"), "email": "b@x", "org_uuid": "o2"},
        }}
        rows = accounts.route_rows(blobs, None, 2_000_000_000.0)
        assert [r["label"] for r in rows] == ["B", "A"]

    def test_a_canceled_plan_is_never_routed(self, monkeypatch):
        monkeypatch.setattr(accounts, "load_resets", lambda: {
            "a@x|o1": {"five_hour_pct": 80.0, "seven_day_pct": 80.0, "last_seen": 2_000_000_000.0},
            "b@x|o2": {"five_hour_pct": 1.0, "seven_day_pct": 1.0, "last_seen": 2_000_000_000.0},
        })
        blobs = {"accounts": {
            "A": {"blob": _live_blob("a"), "email": "a@x", "org_uuid": "o1"},
            "B": {"blob": _live_blob("b"), "email": "b@x", "org_uuid": "o2", "plan_canceled_at": 1},
        }}
        rows = accounts.route_rows(blobs, None, 2_000_000_000.0)
        assert accounts.pick_profile_route(rows, set(), None) == "A"

    def test_a_poll_that_reports_no_five_hour_figure_routes_with_no_limit(self, monkeypatch):
        monkeypatch.setattr(accounts, "load_resets", lambda: {
            "a@x|o1": {"five_hour_pct": None, "seven_day_pct": 54.0, "last_seen": 2_000_000_000.0},
        })
        monkeypatch.setattr(accounts, "load_session_limits", lambda _now: {})
        blobs = {"accounts": {"A": {"blob": _live_blob("a"), "email": "a@x", "org_uuid": "o1"}}}
        rows = accounts.route_rows(blobs, None, 2_000_000_000.0)
        assert rows[0]["five_hour_limited"] is False
        assert accounts.pick_profile_route(rows, set(), None) == "A"

    def test_a_reported_five_hour_figure_gates_routing_on_an_ultra_plan(self, monkeypatch):
        monkeypatch.setattr(accounts, "load_resets", lambda: {
            "a@x|o1": {"five_hour_pct": 100.0, "seven_day_pct": 54.0, "last_seen": 2_000_000_000.0},
        })
        monkeypatch.setattr(accounts, "load_session_limits", lambda _now: {})
        blobs = {"accounts": {
            "A": {"blob": _live_blob("a"), "email": "a@x", "org_uuid": "o1", "plan": "Ultra"},
        }}
        rows = accounts.route_rows(blobs, None, 2_000_000_000.0)
        assert accounts.pick_profile_route(rows, set(), None) is None

    def test_a_detected_session_limit_walls_an_account_reporting_no_five_hour_figure(self, monkeypatch):
        monkeypatch.setattr(accounts, "load_resets", lambda: {
            "a@x|o1": {"five_hour_pct": None, "seven_day_pct": 10.0, "last_seen": 2_000_000_000.0},
        })
        monkeypatch.setattr(accounts, "load_session_limits", lambda _now: {"a@x|o1": {}})
        blobs = {"accounts": {"A": {"blob": _live_blob("a"), "email": "a@x", "org_uuid": "o1"}}}
        rows = accounts.route_rows(blobs, None, 2_000_000_000.0)
        assert accounts.pick_profile_route(rows, set(), None) is None

    def test_route_rows_unknown_axis_sorts_last(self, monkeypatch):
        # C's weekly was never polled → _rate_eligible can't pick it; the board
        # must not show it above fully-known rows ("sorted best-first").
        monkeypatch.setattr(accounts, "load_resets", lambda: {
            "a@x|o1": {"five_hour_pct": 80.0, "seven_day_pct": 80.0},
            "c@x|o3": {"seven_day_pct": 50.0},
        })
        blobs = {"accounts": {
            "A": {"blob": _live_blob("a"), "email": "a@x", "org_uuid": "o1"},
            "C": {"blob": _live_blob("c"), "email": "c@x", "org_uuid": "o3"},
        }}
        rows = accounts.route_rows(blobs, None, 2_000_000_000.0)
        assert [r["label"] for r in rows] == ["A", "C"]

    def test_route_rows_equal_binding_breaks_on_5h(self, monkeypatch):
        monkeypatch.setattr(accounts, "load_resets", lambda: {
            "a@x|o1": {"five_hour_pct": 50.0, "seven_day_pct": 50.0},
            "b@x|o2": {"five_hour_pct": 30.0, "seven_day_pct": 50.0},
        })
        blobs = {"accounts": {
            "A": {"blob": _live_blob("a"), "email": "a@x", "org_uuid": "o1"},
            "B": {"blob": _live_blob("b"), "email": "b@x", "org_uuid": "o2"},
        }}
        rows = accounts.route_rows(blobs, None, 2_000_000_000.0)
        assert [r["label"] for r in rows] == ["B", "A"]


def accounts_row(
    label,
    five_hour,
    expired=False,
    active=False,
    fable=0.0,
    seven_day=0.0,
    stale=False,
):
    return {"label": label, "email": f"{label}@x", "five_hour": five_hour,
            "seven_day": seven_day, "fable": fable, "expired": expired,
            "active": active, "stale": stale}


class TestUsageMapping:
    USAGE = {
        "five_hour": {"utilization": 42, "resets_at": "2026-07-17T22:00:00Z"},
        "seven_day": {"utilization": 18, "resets_at": "2026-07-23T10:00:00Z"},
        "limits": [
            {"kind": "weekly_scoped", "percent": 7, "resets_at": "2026-07-23T10:00:00Z",
             "scope": {"model": {"display_name": "Fable"}}},
            {"kind": "five_hour", "percent": 99},
        ],
    }

    def test_maps_all_fields(self):
        row = accounts.usage_to_reset_row("e@x.io", "org1", self.USAGE, 1784300000)
        assert row["email"] == "e@x.io" and row["org_uuid"] == "org1"
        assert row["five_hour_pct"] == 42
        assert row["five_hour_reset"] == "2026-07-17T22:00:00Z"
        assert row["seven_day_pct"] == 18
        assert row["fable_pct"] == 7
        assert row["fable_label"] == "Fable"
        assert row["last_seen"] == 1784300000

    def test_missing_weekly_is_none(self):
        row = accounts.usage_to_reset_row("e@x.io", "org1", {"five_hour": {}, "seven_day": {}}, 1)
        assert row["fable_pct"] is None and row["fable_label"] is None
        assert row["five_hour_pct"] is None
        assert row["seven_day_pct"] is None

    def test_access_expiry_ms_to_s(self):
        blob = json.dumps({"claudeAiOauth": {"expiresAt": 1784337371728}})
        assert accounts.blob_access_expiry(blob) == 1784337371

    def test_access_expiry_missing(self):
        assert accounts.blob_access_expiry(json.dumps({"claudeAiOauth": {}})) is None


class TestRefreshDormantProfiles:
    @staticmethod
    def _expired_access_blob(token):
        return json.dumps(
            {
                "claudeAiOauth": {
                    "accessToken": token,
                    "refreshToken": "refresh",
                    "expiresAt": 1_000_000,
                    "refreshTokenExpiresAt": 3_000_000_000_000,
                }
            }
        )

    def test_refreshes_expired_dormant_profile_before_polling(self, monkeypatch):
        old = self._expired_access_blob("old")
        new = _live_blob("new")
        blobs = {
            "accounts": {
                "gmail": {"blob": old, "email": "g@x", "org_uuid": "o1"}
            }
        }
        writes = []
        monkeypatch.setattr(accounts.time, "time", lambda: 2_000.0)
        monkeypatch.setattr(accounts, "load_session_leases", list)
        monkeypatch.setattr(accounts, "excluded_labels", set)
        monkeypatch.setattr(accounts, "profile_live_blob", lambda _label: old)
        monkeypatch.setattr(accounts, "kc_read", lambda *_args: None)
        monkeypatch.setattr(accounts, "refresh_blob_access", lambda blob: new)
        monkeypatch.setattr(
            accounts,
            "fetch_profile",
            lambda _token: {
                "account": {"email": "g@x"},
                "organization": {"uuid": "o1"},
            },
        )
        monkeypatch.setattr(
            accounts,
            "write_profile_credentials",
            lambda label, blob: writes.append((label, blob)),
        )
        monkeypatch.setattr(accounts, "load_blobs", lambda: blobs)
        monkeypatch.setattr(accounts, "save_blobs", lambda value: None)

        assert accounts.refresh_dormant_profiles() == 1
        assert blobs["accounts"]["gmail"]["blob"] == new
        assert writes == [("gmail", new)]

    def test_rejects_a_refreshed_profile_with_the_wrong_identity(self, monkeypatch):
        old = self._expired_access_blob("old")
        new = _live_blob("new")
        blobs = {
            "accounts": {
                "gmail": {"blob": old, "email": "g@x", "org_uuid": "o1"}
            }
        }
        monkeypatch.setattr(accounts.time, "time", lambda: 2_000.0)
        monkeypatch.setattr(accounts, "load_session_leases", list)
        monkeypatch.setattr(accounts, "excluded_labels", set)
        monkeypatch.setattr(accounts, "profile_live_blob", lambda _label: old)
        monkeypatch.setattr(accounts, "kc_read", lambda *_args: None)
        monkeypatch.setattr(accounts, "refresh_blob_access", lambda _blob: new)
        monkeypatch.setattr(
            accounts,
            "fetch_profile",
            lambda _token: {
                "account": {"email": "other@x"},
                "organization": {"uuid": "org-other"},
            },
        )
        monkeypatch.setattr(
            accounts,
            "write_profile_credentials",
            lambda *_args: pytest.fail("persisted a mismatched credential"),
        )
        monkeypatch.setattr(accounts, "load_blobs", lambda: blobs)
        saved = []
        monkeypatch.setattr(accounts, "save_blobs", saved.append)

        assert accounts.refresh_dormant_profiles() == 0
        assert blobs["accounts"]["gmail"]["blob"] == old
        assert saved == []

    def test_refreshes_dormant_keychain_profiles_inside_native_claude(
        self,
        monkeypatch,
    ):
        old = self._expired_access_blob("old")
        blobs = {
            "accounts": {
                "work": {"blob": old, "email": "w@x", "org_uuid": "o1"}
            }
        }
        native_refreshes = []
        monkeypatch.setattr(accounts.time, "time", lambda: 2_000.0)
        monkeypatch.setattr(accounts, "load_session_leases", list)
        monkeypatch.setattr(accounts, "excluded_labels", set)
        monkeypatch.setattr(accounts, "profile_live_blob", lambda _label: old)
        monkeypatch.setattr(accounts, "kc_read", lambda *_args: old)
        monkeypatch.setattr(
            accounts,
            "write_profile_credentials",
            lambda *_args: pytest.fail("rewrote a keychain-owned profile"),
        )
        monkeypatch.setattr(
            accounts,
            "refresh_blob_access",
            lambda _blob: pytest.fail("rotated a keychain-owned credential"),
        )
        monkeypatch.setattr(
            accounts,
            "refresh_keychain_profiles",
            lambda labels, _now: native_refreshes.append(labels) or len(labels),
        )
        monkeypatch.setattr(accounts, "load_blobs", lambda: blobs)

        assert accounts.refresh_dormant_profiles() == 1
        assert native_refreshes == [["work"]]

    def test_native_binary_skips_the_router_wrapper(
        self,
        tmp_path,
        monkeypatch,
    ):
        local_bin = tmp_path / ".local" / "bin"
        versions = tmp_path / ".local" / "share" / "claude" / "versions"
        local_bin.mkdir(parents=True)
        versions.mkdir(parents=True)
        wrapper = local_bin / "claude"
        wrapper.write_text("#!/bin/sh\nexec claude-router \"$@\"\n")
        wrapper.chmod(0o755)
        older = versions / "2.1.246"
        newer = versions / "2.1.247"
        for binary in (older, newer):
            binary.write_text("native")
            binary.chmod(0o755)
        os.utime(older, (1, 1))
        os.utime(newer, (2, 2))
        monkeypatch.setattr(accounts, "HOME", tmp_path)
        monkeypatch.delenv("CLAUDE_REAL_BIN", raising=False)

        assert accounts.native_claude_binary() == str(newer)

    def test_the_native_link_is_returned_as_the_file_it_points_to(self, tmp_path, monkeypatch):
        # The refresh probes this path for seconds before it runs it, and an install replaces the link.
        native = tmp_path / ".local" / "bin" / "claude"
        native.parent.mkdir(parents=True)
        version = tmp_path / "2.1.247"
        version.write_text("native")
        version.chmod(0o755)
        native.symlink_to(version)
        monkeypatch.setattr(accounts, "HOME", tmp_path)
        monkeypatch.delenv("CLAUDE_REAL_BIN", raising=False)

        assert accounts.native_claude_binary() == str(version)

    def test_native_refresh_uses_and_reaps_a_zero_worker_transient_daemon(
        self,
        tmp_path,
        monkeypatch,
    ):
        old = self._expired_access_blob("old")
        new = _live_blob("new")
        live = {"blob": old}
        launches = []
        json_paths = []
        process_events = []

        class Process:
            pid = 123

            def poll(self):
                process_events.append("poll")
                return None

            def terminate(self):
                process_events.append("terminate")

            def wait(self, timeout=None):
                process_events.append(("wait", timeout))
                return 0

            def kill(self):
                pytest.fail("killed Claude during native credential refresh")

        def launch(command, **kwargs):
            json_path = Path(command[command.index("--json-path") + 1])
            assert not json_path.exists()
            json_paths.append(json_path)
            launches.append((command, kwargs))
            live["blob"] = new
            return Process()

        monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "must-not-leak")
        monkeypatch.setattr(
            accounts,
            "NATIVE_REFRESH_LOCK_PATH",
            tmp_path / "native-refresh.lock",
        )
        monkeypatch.setattr(
            accounts,
            "native_claude_binary",
            lambda: "/native/claude",
        )
        monkeypatch.setattr(
            accounts,
            "native_profile_refresh_supported",
            lambda _binary: True,
        )
        monkeypatch.setattr(
            accounts,
            "native_profile_path",
            lambda label: tmp_path / "profiles" / label,
        )
        monkeypatch.setattr(
            accounts,
            "NATIVE_REFRESH_LOCK_PATH",
            tmp_path / "native-refresh.lock",
        )
        monkeypatch.setattr(
            accounts,
            "profile_live_blob",
            lambda _label: live["blob"],
        )
        monkeypatch.setattr(accounts.subprocess, "Popen", launch)

        assert accounts.refresh_keychain_profiles(["work"]) == 1
        assert launches[0][0][:4] == [
            "/native/claude",
            "daemon",
            "run",
            "--origin",
        ]
        assert launches[0][1]["env"]["CLAUDE_CONFIG_DIR"] == str(
            tmp_path / "profiles" / "work"
        )
        assert "CLAUDE_CODE_OAUTH_TOKEN" not in launches[0][1]["env"]
        assert launches[0][1]["stdin"] is subprocess.DEVNULL
        assert launches[0][1]["stdout"] is subprocess.DEVNULL
        assert launches[0][1]["stderr"] is subprocess.DEVNULL
        assert launches[0][1]["start_new_session"] is True
        assert len(launches[0][1]["pass_fds"]) == 1
        assert json_paths[0].parent.exists()
        assert process_events == ["poll", "terminate", ("wait", 1.0)]

    def test_native_refresh_lock_remains_held_by_the_daemon(
        self,
        tmp_path,
        monkeypatch,
    ):
        monkeypatch.setattr(
            accounts,
            "NATIVE_REFRESH_LOCK_PATH",
            tmp_path / "native-refresh.lock",
        )

        with accounts.try_native_refresh_lock() as lock:
            assert lock is not None
            child = subprocess.Popen(
                [
                    sys.executable,
                    "-c",
                    "import time; time.sleep(0.2)",
                ],
                pass_fds=(lock.fileno(),),
            )

        with accounts.try_native_refresh_lock() as overlap:
            assert overlap is None

        child.wait(timeout=2)
        with accounts.try_native_refresh_lock() as available:
            assert available is not None

    def test_dormant_refresh_reloads_the_store_before_saving(
        self,
        monkeypatch,
    ):
        old = self._expired_access_blob("old")
        current = {
            "accounts": {
                "work": {"blob": old, "email": "w@x", "org_uuid": "o1"},
                "added": {
                    "blob": _live_blob("added"),
                    "email": "a@x",
                    "org_uuid": "o2",
                },
            }
        }
        saved = []
        monkeypatch.setattr(accounts.time, "time", lambda: 2_000.0)
        monkeypatch.setattr(accounts, "load_blobs", lambda: current)
        monkeypatch.setattr(accounts, "load_session_leases", list)
        monkeypatch.setattr(accounts, "excluded_labels", set)
        monkeypatch.setattr(
            accounts,
            "profile_live_blob",
            lambda label: old if label == "work" else _live_blob("added"),
        )
        monkeypatch.setattr(accounts, "kc_read", lambda *_args: None)
        monkeypatch.setattr(
            accounts,
            "refresh_blob_access",
            lambda _blob: _live_blob("new"),
        )
        monkeypatch.setattr(
            accounts,
            "fetch_profile",
            lambda _token: {
                "account": {"email": "w@x"},
                "organization": {"uuid": "o1"},
            },
        )
        monkeypatch.setattr(accounts, "write_profile_credentials", lambda *_args: None)
        monkeypatch.setattr(
            accounts,
            "save_blobs",
            lambda blobs: saved.append(json.loads(json.dumps(blobs))),
        )

        assert accounts.refresh_dormant_profiles() == 1
        assert set(saved[0]["accounts"]) == {"work", "added"}

    @pytest.mark.parametrize(
        ("version", "help_text", "expected"),
        [
            (
                "2.1.219 (Claude Code)",
                "run [json-path] --json-path <p> --log-file <p>",
                False,
            ),
            ("2.1.220 (Claude Code)", "run [json-path] --json-path <p>", False),
            (
                "2.1.220 (Claude Code)",
                "run [json-path] --json-path <p> --log-file <p>",
                True,
            ),
        ],
    )
    def test_native_refresh_gate_checks_version_and_daemon_contract(
        self,
        version,
        help_text,
        expected,
        monkeypatch,
    ):
        responses = [
            types.SimpleNamespace(returncode=0, stdout=version, stderr=""),
            types.SimpleNamespace(returncode=0, stdout=help_text, stderr=""),
        ]
        monkeypatch.setattr(
            accounts.subprocess,
            "run",
            lambda *_args, **_kwargs: responses.pop(0),
        )

        assert accounts.native_profile_refresh_supported("/native/claude") is expected

    def test_native_refresh_is_disabled_when_the_daemon_contract_is_unknown(
        self,
        monkeypatch,
    ):
        monkeypatch.setattr(
            accounts,
            "native_claude_binary",
            lambda: "/native/claude",
        )
        monkeypatch.setattr(
            accounts,
            "native_profile_refresh_supported",
            lambda _binary: False,
        )
        monkeypatch.setattr(
            accounts.subprocess,
            "Popen",
            lambda *_args, **_kwargs: pytest.fail("launched an unsupported daemon"),
        )

        assert accounts.refresh_keychain_profiles(["work"]) == 0

    def test_manual_refresh_does_not_rotate_keychain_credentials(
        self,
        monkeypatch,
        capsys,
    ):
        old = self._expired_access_blob("old")
        blobs = {
            "accounts": {
                "work": {"blob": old, "email": "w@x", "org_uuid": "o1"}
            }
        }
        monkeypatch.setattr(accounts, "locked", lambda blocking=True: nullcontext())
        monkeypatch.setattr(accounts, "load_blobs", lambda: blobs)
        monkeypatch.setattr(
            accounts,
            "sync_profile_credentials",
            lambda value, persist: set(),
        )
        monkeypatch.setattr(accounts, "kc_read", lambda *_args: old)
        monkeypatch.setattr(
            accounts,
            "refresh_blob_access",
            lambda _blob: pytest.fail("rotated a keychain-owned credential"),
        )

        accounts.cmd_refresh(types.SimpleNamespace(label="work"))

        assert "refreshes inside Claude" in capsys.readouterr().out

    def test_skips_active_and_excluded_profiles(self, monkeypatch):
        old = self._expired_access_blob("old")
        blobs = {
            "accounts": {
                "active": {"blob": old, "email": "a@x", "org_uuid": "o1"},
                "excluded": {"blob": old, "email": "e@x", "org_uuid": "o2"},
            }
        }
        monkeypatch.setattr(accounts.time, "time", lambda: 2_000.0)
        monkeypatch.setattr(
            accounts,
            "load_session_leases",
            lambda: [{"label": "active"}],
        )
        monkeypatch.setattr(accounts, "excluded_labels", lambda: {"excluded"})
        monkeypatch.setattr(
            accounts,
            "refresh_blob_access",
            lambda _blob: pytest.fail("refreshed an unavailable profile"),
        )
        monkeypatch.setattr(accounts, "load_blobs", lambda: blobs)

        assert accounts.refresh_dormant_profiles() == 0

    def test_poll_refreshes_dormant_profiles_first(self, monkeypatch, capsys):
        before = {"accounts": {"before": {}}}
        after = {"accounts": {"after": {}}}
        snapshots = iter([before, after])
        calls = []
        lock_depth = 0

        class TrackingLock:
            def __enter__(self):
                nonlocal lock_depth
                lock_depth += 1

            def __exit__(self, *_args):
                nonlocal lock_depth
                lock_depth -= 1

        monkeypatch.setattr(
            accounts,
            "locked",
            lambda blocking=True: TrackingLock(),
        )
        monkeypatch.setattr(accounts, "watch_lock", nullcontext)
        monkeypatch.setattr(accounts, "load_blobs", lambda: next(snapshots))
        monkeypatch.setattr(
            accounts,
            "sync_profile_credentials",
            lambda value, persist: set(),
        )
        monkeypatch.setattr(
            accounts,
            "refresh_dormant_profiles",
            lambda: (
                pytest.fail("poll held the accounts lock during native refresh")
                if lock_depth
                else calls.append(("refresh",)) or 2
            ),
        )
        monkeypatch.setattr(
            accounts,
            "poll_blobs_usage",
            lambda value: calls.append(("poll", value)) or 4,
        )
        monkeypatch.setattr(
            accounts,
            "write_statusline_snapshot",
            lambda value, error: calls.append(("snapshot", value, error)),
        )
        monkeypatch.setattr(accounts, "shared_snapshot_enabled", lambda: True)

        accounts.cmd_poll(types.SimpleNamespace())

        assert calls == [("refresh",), ("poll", after), ("snapshot", after, None)]
        assert "refreshed usage for 4 account(s)" in capsys.readouterr().out


class TestPollBlobsUsage:
    @pytest.fixture(autouse=True)
    def _no_profile_calls(self, monkeypatch):
        monkeypatch.setattr(accounts, "fetch_profile", lambda _token: None)

    def test_polls_from_a_fresher_profile_keychain_blob(self, monkeypatch):
        stored = json.dumps(
            {
                "claudeAiOauth": {
                    "accessToken": "stored",
                    "refreshToken": "refresh",
                    "expiresAt": 1_000,
                    "refreshTokenExpiresAt": 3_000_000_000_000,
                }
            }
        )
        live = _live_blob("live")
        blobs = {
            "accounts": {
                "work": {
                    "blob": stored,
                    "email": "work@example.com",
                    "org_uuid": "org-work",
                }
            }
        }
        merged = []
        monkeypatch.setattr(accounts.time, "time", lambda: 2_000.0)
        monkeypatch.setattr(accounts, "profile_live_blob", lambda _label: live)
        monkeypatch.setattr(
            accounts,
            "fetch_profile",
            lambda _token: {
                "account": {"email": "work@example.com"},
                "organization": {"uuid": "org-work"},
            },
        )
        monkeypatch.setattr(
            accounts,
            "fetch_usage",
            lambda token: {"five_hour": {"utilization": 12}}
            if token == "live"
            else pytest.fail("polled the stale stored token"),
        )
        monkeypatch.setattr(
            accounts,
            "usage_to_reset_row",
            lambda *_args: {"five_hour_pct": 12},
        )
        monkeypatch.setattr(accounts, "merge_reset_rows", merged.append)

        assert accounts.poll_blobs_usage(blobs) == 1
        assert merged == [
            {
                "work@example.com|org-work": {
                    "five_hour_pct": 12,
                }
            }
        ]

    def test_skips_a_live_profile_with_the_wrong_identity(self, monkeypatch):
        stored = _live_blob("stored")
        live = _live_blob("wrong")
        blobs = {
            "accounts": {
                "work": {
                    "blob": stored,
                    "email": "work@example.com",
                    "org_uuid": "org-work",
                }
            }
        }
        monkeypatch.setattr(accounts.time, "time", lambda: 2_000.0)
        monkeypatch.setattr(accounts, "profile_live_blob", lambda _label: live)
        monkeypatch.setattr(
            accounts,
            "fetch_profile",
            lambda _token: {
                "account": {"email": "other@example.com"},
                "organization": {"uuid": "org-other"},
            },
        )
        monkeypatch.setattr(
            accounts,
            "fetch_usage",
            lambda _token: pytest.fail("polled a mismatched credential"),
        )
        merged = {}
        monkeypatch.setattr(accounts, "merge_reset_rows", merged.update)

        assert accounts.poll_blobs_usage(blobs) == 0
        assert merged == {}

    def test_one_dead_account_does_not_fail_the_poll(self, monkeypatch, capsys):
        blobs = {
            "accounts": {
                "work": {"blob": _live_blob("work"), "email": "work@example.com", "org_uuid": "org-work"},
                "dead": {"blob": _live_blob("dead"), "email": "dead@example.com", "org_uuid": "org-dead"},
            }
        }
        monkeypatch.setattr(accounts.time, "time", lambda: 2_000.0)
        monkeypatch.setattr(accounts, "profile_live_blob", lambda _label: None)
        monkeypatch.setattr(
            accounts,
            "fetch_usage",
            lambda token: {"five_hour": {"utilization": 12}} if token == "work" else None,
        )
        monkeypatch.setattr(accounts, "usage_to_reset_row", lambda *_args: {"five_hour_pct": 12})
        merged = {}
        monkeypatch.setattr(accounts, "merge_reset_rows", merged.update)

        assert accounts.poll_blobs_usage(blobs) == 1

        assert merged == {"work@example.com|org-work": {"five_hour_pct": 12}}
        assert "usage poll failed for 1 account(s)" in capsys.readouterr().err

    def test_every_account_failing_raises(self, monkeypatch):
        blobs = {
            "accounts": {
                "dead": {"blob": _live_blob("dead"), "email": "dead@example.com", "org_uuid": "org-dead"},
            }
        }
        monkeypatch.setattr(accounts.time, "time", lambda: 2_000.0)
        monkeypatch.setattr(accounts, "profile_live_blob", lambda _label: None)
        monkeypatch.setattr(accounts, "fetch_usage", lambda _token: None)
        monkeypatch.setattr(accounts, "merge_reset_rows", lambda _rows: None)

        with pytest.raises(accounts.AccountsError, match="usage poll failed for 1 account"):
            accounts.poll_blobs_usage(blobs)

    def test_a_canceled_plan_is_flagged_not_failed(self, monkeypatch, capsys):
        blobs = {
            "accounts": {
                "work": {"blob": _live_blob("work"), "email": "work@example.com", "org_uuid": "org-work"},
                "lapsed": {"blob": _live_blob("lapsed"), "email": "lapsed@example.com", "org_uuid": "org-lapsed"},
            }
        }

        def fetch(token):
            if token == "lapsed":
                raise accounts.PlanCanceled()
            return {"five_hour": {"utilization": 12}}

        monkeypatch.setattr(accounts.time, "time", lambda: 2_000.0)
        monkeypatch.setattr(accounts, "profile_live_blob", lambda _label: None)
        monkeypatch.setattr(accounts, "fetch_usage", fetch)
        monkeypatch.setattr(accounts, "usage_to_reset_row", lambda *_args: {})
        monkeypatch.setattr(accounts, "merge_reset_rows", lambda _rows: None)
        persisted = []
        monkeypatch.setattr(accounts, "_persist_plan_canceled", lambda *args: persisted.append(args))

        assert accounts.poll_blobs_usage(blobs) == 1

        assert blobs["accounts"]["lapsed"]["plan_canceled_at"] == 2_000
        assert persisted == [("lapsed", True)]
        assert "usage poll failed" not in capsys.readouterr().err

    def test_a_usage_answer_clears_the_canceled_flag(self, monkeypatch):
        blobs = {
            "accounts": {
                "back": {"blob": _live_blob("back"), "email": "back@example.com",
                         "org_uuid": "org-back", "plan_canceled_at": 1_000},
            }
        }
        monkeypatch.setattr(accounts.time, "time", lambda: 2_000.0)
        monkeypatch.setattr(accounts, "profile_live_blob", lambda _label: None)
        monkeypatch.setattr(accounts, "fetch_usage", lambda _token: {"five_hour": {"utilization": 12}})
        monkeypatch.setattr(accounts, "usage_to_reset_row", lambda *_args: {})
        monkeypatch.setattr(accounts, "merge_reset_rows", lambda _rows: None)
        persisted = []
        monkeypatch.setattr(accounts, "_persist_plan_canceled", lambda *args: persisted.append(args))

        accounts.poll_blobs_usage(blobs)

        assert "plan_canceled_at" not in blobs["accounts"]["back"]
        assert persisted == [("back", False)]


class TestFetchUsageRefusals:
    @pytest.mark.parametrize(
        "error_code, canceled",
        [("oauth_not_allowed_for_organization", True), ("some_other_permission_error", False)],
    )
    def test_only_the_org_oauth_refusal_means_canceled(self, monkeypatch, error_code, canceled):
        body = json.dumps({"error": {"type": "permission_error", "details": {"error_code": error_code}}})

        def refuse(_req, timeout):
            raise accounts.urllib.error.HTTPError(
                accounts.USAGE_URL, 403, "Forbidden", {}, io.BytesIO(body.encode())
            )

        monkeypatch.setattr(accounts.urllib.request, "urlopen", refuse)

        if canceled:
            with pytest.raises(accounts.PlanCanceled):
                accounts.fetch_usage("token")
        else:
            assert accounts.fetch_usage("token") is None


def _live_blob(atok, future_ms=3_000_000_000_000):
    # access + refresh both far-future: poll won't skip it, cred isn't expired
    return json.dumps({"claudeAiOauth": {"accessToken": atok, "refreshToken": "r",
                                         "expiresAt": future_ms, "refreshTokenExpiresAt": future_ms}})


def _mcp_login(server):
    return {f"{server}|0123456789abcdef": {"serverName": server, "accessToken": f"{server}-a", "refreshToken": f"{server}-r"}}


class TestLockedReentrant:
    def test_nested_locked_does_not_deadlock(self, tmp_path, monkeypatch):
        monkeypatch.setattr(accounts, "LOCK_PATH", tmp_path / "accounts.lock")
        monkeypatch.setattr(accounts, "_lock_depth", 0)
        done = threading.Event()

        def run():
            with accounts.locked():
                with accounts.locked():  # nested acquire must return, not block
                    pass
            done.set()

        threading.Thread(target=run, daemon=True).start()
        assert done.wait(timeout=5), "nested locked() deadlocked"


class TestLegacyRouteCleanup:
    TARGET = f"gui/{os.getuid()}/com.claude-accounts-route"
    RUN_KWARGS = {"capture_output": True, "text": True, "timeout": 5}

    def _plist(self, tmp_path, monkeypatch, *, create=True):
        plist = tmp_path / "com.claude-accounts-route.plist"
        if create:
            plist.write_text("legacy")
        monkeypatch.setattr(accounts, "LEGACY_ROUTE_AGENT_PATH", plist)
        monkeypatch.setattr(accounts.sys, "platform", "darwin")
        return plist

    def test_removes_plist_before_bootout(self, tmp_path, monkeypatch):
        plist = self._plist(tmp_path, monkeypatch)
        calls = []

        def fake_run(command, **kwargs):
            assert not plist.exists()
            calls.append((command, kwargs))
            return types.SimpleNamespace(returncode=0)

        monkeypatch.setattr(accounts.subprocess, "run", fake_run)

        accounts.retire_legacy_route_agent()

        assert calls == [
            (["launchctl", "print", self.TARGET], self.RUN_KWARGS),
            (["launchctl", "bootout", self.TARGET], self.RUN_KWARGS),
        ]

    def test_loaded_agent_without_plist_is_still_stopped(self, tmp_path, monkeypatch):
        self._plist(tmp_path, monkeypatch, create=False)
        calls = []

        def fake_run(command, **kwargs):
            calls.append((command, kwargs))
            return types.SimpleNamespace(returncode=0)

        monkeypatch.setattr(accounts.subprocess, "run", fake_run)

        accounts.retire_legacy_route_agent()

        assert calls == [
            (["launchctl", "print", self.TARGET], self.RUN_KWARGS),
            (["launchctl", "bootout", self.TARGET], self.RUN_KWARGS),
        ]

    def test_absent_agent_only_probes(self, tmp_path, monkeypatch):
        self._plist(tmp_path, monkeypatch, create=False)
        calls = []

        def fake_run(command, **kwargs):
            calls.append((command, kwargs))
            return types.SimpleNamespace(returncode=113)

        monkeypatch.setattr(accounts.subprocess, "run", fake_run)

        accounts.retire_legacy_route_agent()

        assert calls == [(["launchctl", "print", self.TARGET], self.RUN_KWARGS)]

    def test_bootout_failure_is_retried(self, tmp_path, monkeypatch):
        self._plist(tmp_path, monkeypatch)
        calls = []

        def fake_run(command, **kwargs):
            calls.append((command, kwargs))
            return types.SimpleNamespace(returncode=0 if command[1] == "print" else 5)

        monkeypatch.setattr(accounts.subprocess, "run", fake_run)

        accounts.retire_legacy_route_agent()
        accounts.retire_legacy_route_agent()

        assert [command[1] for command, _ in calls] == [
            "print",
            "bootout",
            "print",
            "bootout",
        ]

    def test_probe_timeout_is_reported_and_retried(self, tmp_path, monkeypatch, capsys):
        self._plist(tmp_path, monkeypatch, create=False)
        calls = []

        def fake_run(command, **kwargs):
            calls.append((command, kwargs))
            raise subprocess.TimeoutExpired(command, kwargs["timeout"])

        monkeypatch.setattr(accounts.subprocess, "run", fake_run)

        accounts.retire_legacy_route_agent()
        accounts.retire_legacy_route_agent()

        assert calls == [
            (["launchctl", "print", self.TARGET], self.RUN_KWARGS),
            (["launchctl", "print", self.TARGET], self.RUN_KWARGS),
        ]
        assert capsys.readouterr().err.count("could not inspect retired route agent") == 2

    def test_unlink_error_does_not_block_bootout(self, tmp_path, monkeypatch, capsys):
        plist = self._plist(tmp_path, monkeypatch)
        calls = []

        original_unlink = Path.unlink

        def fail_unlink(path, *args, **kwargs):
            if path == plist:
                raise PermissionError("denied")
            return original_unlink(path, *args, **kwargs)

        def fake_run(command, **kwargs):
            calls.append((command, kwargs))
            return types.SimpleNamespace(returncode=0)

        monkeypatch.setattr(Path, "unlink", fail_unlink)
        monkeypatch.setattr(accounts.subprocess, "run", fake_run)

        accounts.retire_legacy_route_agent()

        assert [command[1] for command, _ in calls] == ["print", "bootout"]
        assert "could not remove retired route agent" in capsys.readouterr().err

    def test_non_darwin_does_not_touch_plist(self, tmp_path, monkeypatch):
        plist = self._plist(tmp_path, monkeypatch)
        monkeypatch.setattr(accounts.sys, "platform", "linux")
        monkeypatch.setattr(
            accounts.subprocess,
            "run",
            lambda *args, **kwargs: pytest.fail("launchctl called"),
        )

        accounts.retire_legacy_route_agent()

        assert plist.exists()

    def test_main_retires_agent_before_parsing(self, monkeypatch):
        calls = []
        monkeypatch.setattr(
            accounts,
            "retire_legacy_route_agent",
            lambda: calls.append(True),
            raising=False,
        )

        with pytest.raises(SystemExit):
            accounts.main(["route"])

        assert calls == [True]

def _pins_off(tmp_path, monkeypatch):
    monkeypatch.setattr(accounts, "CONF_PATH", tmp_path / "statusline.conf")
    accounts.CONF_PATH.write_text("ACCOUNTS_PINS=0\n")


def _pins_unreadable(tmp_path, monkeypatch):
    real = accounts._read_conf_var
    monkeypatch.setattr(
        accounts, "_read_conf_var", lambda name: None if name == "ACCOUNTS_PINS" else real(name)
    )


def test_a_conf_read_that_times_out_is_unknown(tmp_path, monkeypatch):
    monkeypatch.setattr(accounts, "CONF_PATH", tmp_path / "statusline.conf")
    accounts.CONF_PATH.write_text("ACCOUNTS_PINS=0\n")

    def timeout(*_args, **_kwargs):
        raise subprocess.TimeoutExpired("bash", 5)

    monkeypatch.setattr(accounts.subprocess, "run", timeout)

    assert accounts._read_conf_var("ACCOUNTS_PINS") is None


class TestCmdSet:
    def _paths(self, tmp_path, monkeypatch):
        monkeypatch.setattr(accounts, "LOCK_PATH", tmp_path / "accounts.lock")
        monkeypatch.setattr(accounts, "CRED_FILE", tmp_path / ".credentials.json")
        monkeypatch.setattr(accounts, "MODE_PATH", tmp_path / "mode.json")
        monkeypatch.setattr(accounts, "BLOBS_PATH", tmp_path / "blobs.json")
        monkeypatch.setattr(accounts, "PROFILES_PATH", tmp_path / "profiles")
        monkeypatch.setattr(accounts, "CLAUDE_HOME", tmp_path / "claude")
        monkeypatch.setattr(accounts, "CLAUDE_STATE_PATH", tmp_path / ".claude.json")
        monkeypatch.setattr(accounts, "_lock_depth", 0)
        accounts.CLAUDE_HOME.mkdir()
        accounts.CLAUDE_STATE_PATH.write_text('{"hasCompletedOnboarding": true}')

    def test_refuses_expired_blob(self, tmp_path, monkeypatch):
        self._paths(tmp_path, monkeypatch)
        expired = _live_blob("a", future_ms=1_000_000_000_000)  # 2001, past
        monkeypatch.setattr(accounts, "load_blobs", lambda: {"accounts": {"B": {"blob": expired}}})
        with pytest.raises(SystemExit):
            accounts.cmd_set(types.SimpleNamespace(label="B"))
        assert not accounts.MODE_PATH.exists()

    def test_refuses_a_server_rejected_login(self, tmp_path, monkeypatch, capsys):
        self._paths(tmp_path, monkeypatch)
        rejected = {"blob": _live_blob("a"), "auth_dead_at": 1}
        monkeypatch.setattr(
            accounts,
            "load_blobs",
            lambda: {"accounts": {"B": rejected}},
        )
        monkeypatch.setattr(
            accounts,
            "sync_profile_credentials",
            lambda *_args, **_kwargs: set(),
        )

        with pytest.raises(SystemExit):
            accounts.cmd_set(types.SimpleNamespace(label="B"))

        assert not accounts.MODE_PATH.exists()
        assert "login is unusable" in capsys.readouterr().err

    def test_pins_native_profile_without_touching_global_credentials(self, tmp_path, monkeypatch):
        self._paths(tmp_path, monkeypatch)
        live = _live_blob("a")
        monkeypatch.setattr(accounts, "load_blobs", lambda: {"accounts": {"B": {"blob": live}}})
        accounts.cmd_set(types.SimpleNamespace(label="B"))
        assert json.loads(accounts.MODE_PATH.read_text()) == {
            "version": 2,
            "mode": "set",
            "label": "B",
            "global_generation": 1,
        }
        assert (accounts.PROFILES_PATH / "B" / ".credentials.json").read_text() == live
        assert not accounts.CRED_FILE.exists()

    def test_pins_off_refuses_a_global_pin(self, tmp_path, monkeypatch):
        self._paths(tmp_path, monkeypatch)
        _pins_off(tmp_path, monkeypatch)
        monkeypatch.setattr(
            accounts, "load_blobs", lambda: {"accounts": {"B": {"blob": _live_blob("a")}}}
        )

        with pytest.raises(accounts.AccountsError, match="ACCOUNTS_PINS=0"):
            accounts.cmd_set(types.SimpleNamespace(label="B"))

        assert not accounts.MODE_PATH.exists()


class TestCmdRoutingMode:
    @pytest.mark.parametrize(
        ("command", "mode"),
        [(accounts.cmd_auto, "auto"), (accounts.cmd_fable, "fable")],
    )
    def test_explicit_mode_wins_over_a_login_pin_during_sync(
        self,
        tmp_path,
        monkeypatch,
        command,
        mode,
    ):
        monkeypatch.setattr(accounts, "MODE_PATH", tmp_path / "mode.json")
        monkeypatch.setattr(accounts, "load_blobs", lambda: {"accounts": {}})

        def sync(_blobs, *, persist):
            assert not persist
            accounts.save_mode("set", "target")
            return set()

        monkeypatch.setattr(accounts, "sync_profile_credentials", sync)
        monkeypatch.setattr(accounts, "route_rows", lambda *_args: [])
        monkeypatch.setattr(accounts, "excluded_labels", set)

        command(types.SimpleNamespace())

        assert accounts.load_mode() == {"mode": mode, "label": None}


class TestCmdStatus:
    def test_captures_default_profile_login_before_rendering(self, monkeypatch, capsys):
        blobs = {"version": 1, "accounts": {}}
        captured = []
        monkeypatch.setattr(accounts, "locked", lambda blocking=True: nullcontext())
        monkeypatch.setattr(accounts, "load_blobs", lambda: blobs)
        monkeypatch.setattr(
            accounts,
            "capture_live_to_blobs",
            lambda value: captured.append(value) or "gmail",
        )
        monkeypatch.setattr(accounts, "sync_profile_credentials", lambda value, persist: set())
        monkeypatch.setattr(accounts, "load_mode", lambda: {"mode": "auto", "label": None})
        monkeypatch.setattr(accounts, "route_rows", lambda value, active, now: [])
        monkeypatch.setattr(accounts, "excluded_labels", set)

        accounts.cmd_status(types.SimpleNamespace())

        assert captured == [blobs]
        assert "mode: AUTO" in capsys.readouterr().out

    @pytest.mark.parametrize(
        "command", [accounts.cmd_status, accounts.cmd_auto, accounts.cmd_fable], ids=["status", "auto", "fable"]
    )
    def test_the_account_named_next_counts_the_sessions_there_as_a_launch_does(self, command, monkeypatch, capsys):
        monkeypatch.setattr(accounts, "locked", lambda blocking=True: nullcontext())
        monkeypatch.setattr(accounts, "load_blobs", lambda: {"accounts": {}})
        monkeypatch.setattr(accounts, "capture_live_to_blobs", lambda blobs: None)
        monkeypatch.setattr(accounts, "sync_profile_credentials", lambda blobs, persist: set())
        monkeypatch.setattr(accounts, "load_mode", lambda: {"mode": "auto", "label": None})
        monkeypatch.setattr(accounts, "save_mode", lambda mode, label: None)
        monkeypatch.setattr(accounts, "excluded_labels", set)
        monkeypatch.setattr(accounts, "pacing_today", lambda rows=None, now=None: None)
        monkeypatch.setattr(
            accounts,
            "route_rows",
            lambda blobs, active, now: [accounts_row(label, 87.0, seven_day=10.0, fable=100.0) for label in ("first", "second")],
        )
        monkeypatch.setattr(accounts, "load_session_leases", lambda: [{"pid": 1, "label": "first"}])

        command(types.SimpleNamespace())

        assert re.search(r"(general:|next:?) second", capsys.readouterr().out)

    def test_marks_excluded_accounts(self, monkeypatch, capsys):
        monkeypatch.setattr(accounts, "locked", lambda blocking=True: nullcontext())
        monkeypatch.setattr(accounts, "load_blobs", lambda: {"accounts": {}})
        monkeypatch.setattr(accounts, "capture_live_to_blobs", lambda blobs: None)
        monkeypatch.setattr(accounts, "sync_profile_credentials", lambda blobs, persist: set())
        monkeypatch.setattr(accounts, "load_mode", lambda: {"mode": "auto", "label": None})
        monkeypatch.setattr(
            accounts,
            "route_rows",
            lambda blobs, active, now: [accounts_row("gmail", 10.0, seven_day=20.0)],
        )
        monkeypatch.setattr(accounts, "excluded_labels", lambda: {"gmail"})

        accounts.cmd_status(types.SimpleNamespace())

        output = capsys.readouterr().out
        assert "gmail" in output
        assert "[excluded]" in output

    def test_labels_pane_local_set_mode(self, monkeypatch, capsys):
        monkeypatch.setattr(accounts, "locked", lambda blocking=True: nullcontext())
        monkeypatch.setattr(accounts, "load_blobs", lambda: {"accounts": {}})
        monkeypatch.setattr(accounts, "capture_live_to_blobs", lambda blobs: None)
        monkeypatch.setattr(accounts, "sync_profile_credentials", lambda blobs, persist: set())
        monkeypatch.setattr(
            accounts,
            "load_mode",
            lambda: {"mode": "set", "label": "work", "policy_scope": "pane"},
        )
        monkeypatch.setattr(accounts, "route_rows", lambda blobs, active, now: [])
        monkeypatch.setattr(accounts, "excluded_labels", set)

        accounts.cmd_status(types.SimpleNamespace())

        assert "mode: PANE → work" in capsys.readouterr().out

    def test_set_mode_status_matches_the_forced_runtime_target(
        self,
        monkeypatch,
        capsys,
    ):
        monkeypatch.setattr(
            accounts,
            "locked",
            lambda blocking=True: nullcontext(),
        )
        monkeypatch.setattr(accounts, "load_blobs", lambda: {"accounts": {}})
        monkeypatch.setattr(
            accounts,
            "capture_live_to_blobs",
            lambda blobs: None,
        )
        monkeypatch.setattr(
            accounts,
            "sync_profile_credentials",
            lambda blobs, persist: set(),
        )
        monkeypatch.setattr(
            accounts,
            "load_mode",
            lambda: {"mode": "set", "label": "work"},
        )
        monkeypatch.setattr(
            accounts,
            "route_rows",
            lambda blobs, active, now: [
                accounts_row("safe", 5.0, seven_day=5.0),
                accounts_row(
                    "work",
                    100.0,
                    seven_day=100.0,
                    fable=100.0,
                ),
            ],
        )
        monkeypatch.setattr(accounts, "excluded_labels", lambda: {"work"})

        accounts.cmd_status(types.SimpleNamespace())

        output = capsys.readouterr().out
        assert "general: work" in output
        assert "fable: (none free)" in output


class TestNativeProfiles:
    def _paths(self, tmp_path, monkeypatch):
        monkeypatch.setattr(accounts, "PROFILES_PATH", tmp_path / "profiles")
        monkeypatch.setattr(accounts, "CLAUDE_HOME", tmp_path / "claude")
        monkeypatch.setattr(accounts, "CLAUDE_STATE_PATH", tmp_path / ".claude.json")
        monkeypatch.setattr(accounts, "MIRROR_LOG", tmp_path / "accounts-mirror.log")
        accounts.CLAUDE_HOME.mkdir()
        (accounts.CLAUDE_HOME / "projects").mkdir()
        (accounts.CLAUDE_HOME / "settings.json").write_text("{}")
        accounts.CLAUDE_STATE_PATH.write_text(json.dumps({
            "hasCompletedOnboarding": True,
            "modelAccessCache": ["fable"],
            "oauthAccount": {"emailAddress": "wrong@example.com"},
            "projects": {"/repo": {"hasTrustDialogAccepted": True}},
            "userID": "wrong-user",
        }))

    def test_creates_isolated_native_profile_with_shared_session_state(self, tmp_path, monkeypatch):
        self._paths(tmp_path, monkeypatch)
        blob = _live_blob("gmail")
        profile = accounts.ensure_native_profile("gmail", {"blob": blob})

        assert (profile / ".credentials.json").read_text() == blob
        assert (profile.stat().st_mode & 0o777) == 0o700
        assert ((profile / ".credentials.json").stat().st_mode & 0o777) == 0o600
        assert (profile / "projects").resolve() == (accounts.CLAUDE_HOME / "projects").resolve()
        state = json.loads((profile / ".claude.json").read_text())
        assert state["hasCompletedOnboarding"] is True
        assert state["projects"]["/repo"]["hasTrustDialogAccepted"] is True
        assert "oauthAccount" not in state
        assert "modelAccessCache" not in state
        assert "userID" not in state

    def test_existing_profile_credential_is_authoritative(self, tmp_path, monkeypatch):
        self._paths(tmp_path, monkeypatch)
        first = _live_blob("first")
        second = _live_blob("second")
        profile = accounts.ensure_native_profile("gmail", {"blob": first})
        accounts._write_0600(profile / ".credentials.json", second)
        accounts.ensure_native_profile("gmail", {"blob": first})
        assert (profile / ".credentials.json").read_text() == second

    def test_invalid_profile_credential_is_restored_from_store(self, tmp_path, monkeypatch):
        self._paths(tmp_path, monkeypatch)
        stored = _live_blob("stored")
        profile = accounts.ensure_native_profile("gmail", {"blob": stored})
        accounts._write_0600(profile / ".credentials.json", "truncated-json")

        accounts.ensure_native_profile("gmail", {"blob": stored})

        assert (profile / ".credentials.json").read_text() == stored

    def test_sync_repairs_an_empty_profile_keychain_item(
        self,
        tmp_path,
        monkeypatch,
    ):
        self._paths(tmp_path, monkeypatch)
        stored = _live_blob("stored")
        profile = accounts.ensure_native_profile("gmail", {"blob": stored})
        (profile / ".credentials.json").unlink()
        invalid_item = json.dumps(
            {
                "claudeAiOauth": {
                    "accessToken": "",
                    "refreshToken": "",
                    "refreshTokenExpiresAt": 3_000_000_000_000,
                },
                "mcpOAuth": _mcp_login("linear"),
            }
        )
        service = accounts.profile_keychain_service("gmail")
        deleted = []
        monkeypatch.setattr(
            accounts,
            "kc_read",
            lambda requested, account=None: (
                invalid_item if requested == service and not deleted else None
            ),
        )
        monkeypatch.setattr(
            accounts,
            "kc_delete",
            lambda requested: deleted.append(requested) or True,
        )
        blobs = {
            "accounts": {
                "gmail": {
                    "blob": stored,
                    "email": "same@example.com",
                    "org_uuid": "same-org",
                    "auth_dead_at": 1,
                }
            }
        }

        assert accounts.sync_profile_credentials(blobs, persist=False) == set()
        assert deleted == [service]
        assert json.loads((profile / ".credentials.json").read_text()) == {
            **json.loads(stored),
            "mcpOAuth": _mcp_login("linear"),
        }
        assert "auth_dead_at" not in blobs["accounts"]["gmail"]

    def test_reset_without_mcp_logins_leaves_the_profile_file_alone(
        self,
        tmp_path,
        monkeypatch,
    ):
        self._paths(tmp_path, monkeypatch)
        stored = _live_blob("stored")
        profile = accounts.ensure_native_profile("gmail", {"blob": stored})
        service = accounts.profile_keychain_service("gmail")
        deleted = []
        monkeypatch.setattr(accounts, "kc_read", lambda requested, account=None: _live_blob("item"))
        monkeypatch.setattr(accounts, "kc_delete", lambda requested: deleted.append(requested) or True)

        assert accounts.reset_profile_keychain("gmail") is True
        assert deleted == [service]
        assert (profile / ".credentials.json").read_text() == stored

    def test_syncs_claude_rotated_profile_credential(self, tmp_path, monkeypatch):
        self._paths(tmp_path, monkeypatch)
        old = _live_blob("old")
        new = _live_blob("new")
        profile = accounts.ensure_native_profile("gmail", {"blob": old})
        accounts._write_0600(profile / ".credentials.json", new)
        blobs = {
            "accounts": {
                "gmail": {
                    "blob": old,
                    "email": "same@example.com",
                    "org_uuid": "same-org",
                }
            }
        }
        monkeypatch.setattr(
            accounts,
            "fetch_profile",
            lambda token: {
                "account": {"email": "same@example.com"},
                "organization": {"uuid": "same-org"},
            },
        )

        assert accounts.sync_profile_credentials(blobs, persist=False) == set()
        assert blobs["accounts"]["gmail"]["blob"] == new

    @pytest.mark.parametrize(
        ("actual_email", "actual_org"),
        [
            ("other@example.com", "same-org"),
            ("same@example.com", "other-org"),
        ],
    )
    def test_rejects_rotated_credential_from_a_different_identity(
        self,
        tmp_path,
        monkeypatch,
        capsys,
        actual_email,
        actual_org,
    ):
        self._paths(tmp_path, monkeypatch)
        old = _live_blob("old")
        new = _live_blob("new")
        profile = accounts.ensure_native_profile("gmail", {"blob": old})
        accounts._write_0600(profile / ".credentials.json", new)
        blobs = {
            "accounts": {
                "gmail": {
                    "blob": old,
                    "email": "same@example.com",
                    "org_uuid": "same-org",
                }
            }
        }
        monkeypatch.setattr(
            accounts,
            "fetch_profile",
            lambda token: {
                "account": {"email": actual_email},
                "organization": {"uuid": actual_org},
            },
        )

        assert accounts.sync_profile_credentials(blobs, persist=False) == set()
        assert blobs["accounts"]["gmail"]["blob"] == old
        assert "auth_dead_at" not in blobs["accounts"]["gmail"]
        assert (profile / ".credentials.json").read_text() == old
        assert "repaired gmail profile login" in capsys.readouterr().err

    @pytest.mark.parametrize(
        ("initial_mode", "initial_label"),
        [("auto", None), ("set", "current")],
    )
    def test_known_profile_login_pins_the_target(
        self,
        tmp_path,
        monkeypatch,
        initial_mode,
        initial_label,
    ):
        self._paths(tmp_path, monkeypatch)
        monkeypatch.setattr(accounts, "MODE_PATH", tmp_path / "mode.json")
        current_blob = _live_blob("current")
        login_blob = _live_blob("login")
        target_blob = _live_blob("target")
        current_profile = accounts.ensure_native_profile(
            "current",
            {"blob": current_blob},
        )
        target_profile = accounts.ensure_native_profile(
            "target",
            {"blob": target_blob},
        )
        accounts._write_0600(current_profile / ".credentials.json", login_blob)
        blobs = {
            "accounts": {
                "current": {
                    "blob": current_blob,
                    "email": "current@example.com",
                    "org_uuid": "current-org",
                },
                "target": {
                    "blob": target_blob,
                    "email": "target@example.com",
                    "org_uuid": "target-org",
                },
            }
        }
        monkeypatch.setattr(
            accounts,
            "fetch_profile",
            lambda _token: {
                "account": {"email": "target@example.com"},
                "organization": {"uuid": "target-org"},
            },
        )
        monkeypatch.setattr(
            accounts,
            "load_label_pairs",
            lambda: [("target", "target@example.com", "target-org")],
        )
        accounts.save_mode(initial_mode, initial_label)

        assert accounts.sync_profile_credentials(blobs, persist=False) == set()
        assert accounts.load_mode() == {"mode": "set", "label": "target"}
        assert (current_profile / ".credentials.json").read_text() == current_blob
        assert (target_profile / ".credentials.json").read_text() == target_blob

    @pytest.mark.parametrize("pins_setting", [_pins_off, _pins_unreadable])
    def test_known_profile_login_with_pins_off_leaves_routing_alone(
        self, tmp_path, monkeypatch, pins_setting
    ):
        self._paths(tmp_path, monkeypatch)
        monkeypatch.setattr(accounts, "MODE_PATH", tmp_path / "mode.json")
        current_blob = _live_blob("current")
        current_profile = accounts.ensure_native_profile("current", {"blob": current_blob})
        accounts.ensure_native_profile("target", {"blob": _live_blob("target")})
        accounts._write_0600(current_profile / ".credentials.json", _live_blob("login"))
        blobs = {
            "accounts": {
                "current": {"blob": current_blob, "email": "current@example.com", "org_uuid": "current-org"},
                "target": {"blob": _live_blob("target"), "email": "target@example.com", "org_uuid": "target-org"},
            }
        }
        monkeypatch.setattr(
            accounts,
            "fetch_profile",
            lambda _token: {
                "account": {"email": "target@example.com"},
                "organization": {"uuid": "target-org"},
            },
        )
        monkeypatch.setattr(
            accounts,
            "load_label_pairs",
            lambda: [("target", "target@example.com", "target-org")],
        )
        accounts.save_mode("auto", None)
        before = accounts.MODE_PATH.read_text()
        pins_setting(tmp_path, monkeypatch)

        assert accounts.sync_profile_credentials(blobs, persist=False) == set()

        assert accounts.MODE_PATH.read_text() == before

    def test_known_fallback_profile_login_preserves_pane_scope(
        self,
        tmp_path,
        monkeypatch,
    ):
        self._paths(tmp_path, monkeypatch)
        monkeypatch.setattr(accounts, "LOCK_PATH", tmp_path / "accounts.lock")
        monkeypatch.setattr(accounts, "BLOBS_PATH", tmp_path / "blobs.json")
        monkeypatch.setattr(accounts, "MODE_PATH", tmp_path / "mode.json")
        monkeypatch.setattr(accounts, "PANE_PINS_PATH", tmp_path / "pane-pins")
        monkeypatch.setattr(accounts, "PANE_SALT_PATH", tmp_path / "pane-salt")
        monkeypatch.setattr(accounts, "_lock_depth", 0)
        monkeypatch.setattr(accounts, "pane_key", lambda env=None: "a" * 64)
        monkeypatch.setattr(
            accounts,
            "load_label_pairs",
            lambda: [("current", "current@example.com", "current-org")],
        )
        current_blob = _live_blob("current")
        login_blob = _live_blob("login")
        target_blob = _live_blob("target")
        current_profile = accounts.ensure_native_profile("current", {"blob": current_blob})
        accounts.ensure_native_profile("target", {"blob": target_blob})
        accounts._write_0600(current_profile / ".credentials.json", login_blob)
        blobs = {
            "accounts": {
                "current": {
                    "blob": current_blob,
                    "email": "current@example.com",
                    "org_uuid": "current-org",
                },
                "target": {
                    "blob": target_blob,
                    "email": "target@example.com",
                    "org_uuid": "target-org",
                },
            }
        }
        monkeypatch.setattr(
            accounts,
            "fetch_profile",
            lambda _token: {
                "account": {"email": "target@example.com"},
                "organization": {"uuid": "target-org"},
            },
        )
        accounts.save_mode("auto", None)
        accounts.save_pane_pin("current")
        generation = json.loads(accounts.MODE_PATH.read_text())["global_generation"]
        accounts._write_0600(
            accounts.PANE_PINS_PATH / f'{"b" * 64}.json',
            json.dumps(
                {
                    "version": 1,
                    "label": "current",
                    "base_global_generation": generation,
                }
            ),
        )

        assert accounts.sync_profile_credentials(blobs, persist=False) == set()

        assert accounts.load_mode() == {
            "mode": "set",
            "label": "target",
            "policy_scope": "pane",
        }
        assert json.loads(accounts.MODE_PATH.read_text())["mode"] == "auto"
        other_pin = json.loads(
            (accounts.PANE_PINS_PATH / f'{"b" * 64}.json').read_text()
        )
        assert other_pin["label"] == "current"

    def test_known_profile_login_revives_and_pins_an_expired_target(
        self,
        tmp_path,
        monkeypatch,
    ):
        self._paths(tmp_path, monkeypatch)
        monkeypatch.setattr(accounts, "MODE_PATH", tmp_path / "mode.json")
        monkeypatch.setattr(accounts, "BLOBS_PATH", tmp_path / "blobs.json")
        current_blob = _live_blob("current")
        login_blob = _live_blob("login")
        expired_target = _live_blob("target", future_ms=1_000_000_000_000)
        current_profile = accounts.ensure_native_profile(
            "current",
            {"blob": current_blob},
        )
        target_profile = accounts.ensure_native_profile(
            "target",
            {"blob": expired_target},
        )
        source_login = json.dumps({**json.loads(login_blob), "mcpOAuth": _mcp_login("notion")})
        accounts._write_0600(current_profile / ".credentials.json", source_login)
        target_item = json.dumps({**json.loads(expired_target), "mcpOAuth": _mcp_login("linear")})
        blobs = {
            "accounts": {
                "current": {
                    "blob": current_blob,
                    "email": "current@example.com",
                    "org_uuid": "current-org",
                },
                "target": {
                    "blob": expired_target,
                    "email": "target@example.com",
                    "org_uuid": "target-org",
                    "auth_dead_at": 1,
                },
            }
        }
        target_service = accounts.profile_keychain_service("target")
        deleted = []
        monkeypatch.setattr(
            accounts,
            "kc_read",
            lambda service, account=None: (
                target_item if service == target_service and not deleted else None
            ),
        )
        monkeypatch.setattr(
            accounts,
            "kc_delete",
            lambda service: deleted.append(service) or True,
        )
        monkeypatch.setattr(
            accounts,
            "fetch_profile",
            lambda _token: {
                "account": {"email": "target@example.com"},
                "organization": {"uuid": "target-org"},
            },
        )
        monkeypatch.setattr(
            accounts,
            "load_label_pairs",
            lambda: [("target", "target@example.com", "target-org")],
        )
        accounts.save_mode("auto", None)

        assert accounts.sync_profile_credentials(blobs, persist=False) == set()
        assert accounts.load_mode() == {"mode": "set", "label": "target"}
        target_login = {**json.loads(login_blob), "mcpOAuth": _mcp_login("linear")}
        assert deleted == [target_service]
        assert json.loads(blobs["accounts"]["target"]["blob"]) == target_login
        assert "auth_dead_at" not in blobs["accounts"]["target"]
        assert json.loads(accounts.load_blobs()["accounts"]["target"]["blob"]) == target_login
        current_file = json.loads((current_profile / ".credentials.json").read_text())
        assert current_file["claudeAiOauth"] == json.loads(current_blob)["claudeAiOauth"]
        assert json.loads((target_profile / ".credentials.json").read_text()) == target_login

    def test_removes_only_the_mismatched_profile_keychain_item(
        self,
        tmp_path,
        monkeypatch,
    ):
        self._paths(tmp_path, monkeypatch)
        old = _live_blob("old")
        new_item = json.dumps({**json.loads(_live_blob("new")), "mcpOAuth": _mcp_login("linear")})
        profile = accounts.ensure_native_profile("gmail", {"blob": old})
        (profile / ".claude.json").write_text(
            json.dumps(
                {
                    "oauthAccount": {"emailAddress": "other@example.com"},
                    "userID": "wrong-user",
                    "theme": "dark",
                }
            )
        )
        blobs = {
            "accounts": {
                "gmail": {
                    "blob": old,
                    "email": "same@example.com",
                    "org_uuid": "same-org",
                    "auth_dead_at": 1,
                }
            }
        }
        service = accounts.profile_keychain_service("gmail")
        deleted = []
        monkeypatch.setattr(
            accounts,
            "kc_read",
            lambda requested, account=None: (
                new_item if requested == service and not deleted else None
            ),
        )
        monkeypatch.setattr(
            accounts,
            "kc_delete",
            lambda requested: deleted.append(requested) or True,
        )

        def profile_for(token):
            if token == "new":
                return {
                    "account": {"email": "other@example.com"},
                    "organization": {"uuid": "other-org"},
                }
            return {
                "account": {"email": "same@example.com"},
                "organization": {"uuid": "same-org"},
            }

        monkeypatch.setattr(accounts, "fetch_profile", profile_for)

        assert accounts.sync_profile_credentials(blobs, persist=False) == set()
        assert deleted == [service]
        assert "auth_dead_at" not in blobs["accounts"]["gmail"]
        assert json.loads(accounts.profile_live_blob("gmail")) == {
            **json.loads(old),
            "mcpOAuth": _mcp_login("linear"),
        }
        state = json.loads((profile / ".claude.json").read_text())
        assert "oauthAccount" not in state
        assert "userID" not in state
        assert state["theme"] == "dark"

    def test_does_not_persist_an_unverified_rotation(self, tmp_path, monkeypatch):
        self._paths(tmp_path, monkeypatch)
        old = _live_blob("old")
        new = _live_blob("new")
        profile = accounts.ensure_native_profile("gmail", {"blob": old})
        accounts._write_0600(profile / ".credentials.json", new)
        blobs = {
            "accounts": {
                "gmail": {
                    "blob": old,
                    "email": "same@example.com",
                    "org_uuid": "same-org",
                }
            }
        }
        monkeypatch.setattr(accounts, "fetch_profile", lambda token: None)

        assert accounts.sync_profile_credentials(blobs, persist=False) == {"gmail"}
        assert blobs["accounts"]["gmail"]["blob"] == old
        assert (profile / ".credentials.json").read_text() == new

    def test_establishes_missing_stored_identity_before_accepting_rotation(
        self, tmp_path, monkeypatch
    ):
        self._paths(tmp_path, monkeypatch)
        old = _live_blob("old")
        new = _live_blob("new")
        profile = accounts.ensure_native_profile("gmail", {"blob": old})
        accounts._write_0600(profile / ".credentials.json", new)
        blobs = {"accounts": {"gmail": {"blob": old}}}

        def profile_for(token):
            if token == "old":
                return {
                    "account": {"email": "old@example.com"},
                    "organization": {"uuid": "old-org"},
                }
            return {
                "account": {"email": "other@example.com"},
                "organization": {"uuid": "other-org"},
            }

        monkeypatch.setattr(accounts, "fetch_profile", profile_for)

        assert accounts.sync_profile_credentials(blobs, persist=False) == set()
        entry = blobs["accounts"]["gmail"]
        # The wrong profile identity is discarded and the stored identity remains usable.
        assert entry["blob"] == old
        assert "auth_dead_at" not in entry
        assert (profile / ".credentials.json").read_text() == old

    @pytest.mark.parametrize("stored_blob", ["", "truncated-json"])
    def test_does_not_restore_an_unusable_stored_credential(
        self, tmp_path, monkeypatch, stored_blob
    ):
        self._paths(tmp_path, monkeypatch)
        new = _live_blob("new")
        profile = accounts.native_profile_path("gmail")
        profile.mkdir(parents=True)
        accounts._write_0600(profile / ".credentials.json", new)
        blobs = {
            "accounts": {
                "gmail": {
                    "blob": stored_blob,
                    "email": "old@example.com",
                    "org_uuid": "old-org",
                }
            }
        }
        monkeypatch.setattr(
            accounts,
            "fetch_profile",
            lambda token: {
                "account": {"email": "other@example.com"},
                "organization": {"uuid": "other-org"},
            },
        )

        assert accounts.sync_profile_credentials(blobs, persist=False) == {"gmail"}
        assert (profile / ".credentials.json").read_text() == new


class TestLoadBlobs:
    def test_corrupt_store_is_preserved_not_destroyed(self, tmp_path, monkeypatch):
        blobs_path = tmp_path / "blobs.json"
        blobs_path.write_text("NOT JSON {{{")
        monkeypatch.setattr(accounts, "BLOBS_PATH", blobs_path)
        monkeypatch.setattr(accounts, "MIRROR_LOG", tmp_path / "log")  # keep log_line off real paths
        with pytest.raises(accounts.AccountsError, match="corrupt"):
            accounts.load_blobs()
        backups = list(tmp_path.glob("blobs.json.corrupt.*"))
        assert len(backups) == 1 and backups[0].read_text() == "NOT JSON {{{"
        with pytest.raises(accounts.AccountsError, match="corrupt"):
            accounts.load_blobs()
        assert len(list(tmp_path.glob("blobs.json.corrupt.*"))) == 1

    def test_missing_store_returns_empty_without_backup(self, tmp_path, monkeypatch):
        monkeypatch.setattr(accounts, "BLOBS_PATH", tmp_path / "nope.json")
        assert accounts.load_blobs() == {"version": 1, "accounts": {}}
        assert not list(tmp_path.glob("*.corrupt.*"))

    def test_unreadable_store_refuses_instead_of_empty(self, tmp_path, monkeypatch):
        # present-but-unreadable (perms) must NOT read as empty — the next capture
        # would overwrite the store with a single account.
        blobs_path = tmp_path / "blobs.json"
        blobs_path.write_text('{"version": 1, "accounts": {"a": {}, "b": {}}}')
        blobs_path.chmod(0o000)
        monkeypatch.setattr(accounts, "BLOBS_PATH", blobs_path)
        try:
            with pytest.raises(accounts.AccountsError):
                accounts.load_blobs()
        finally:
            blobs_path.chmod(0o600)

    def test_non_dict_store_is_preserved_and_rejected(self, tmp_path, monkeypatch):
        blobs_path = tmp_path / "blobs.json"
        blobs_path.write_text("[1, 2, 3]")
        monkeypatch.setattr(accounts, "BLOBS_PATH", blobs_path)
        monkeypatch.setattr(accounts, "MIRROR_LOG", tmp_path / "log")
        with pytest.raises(accounts.AccountsError, match="invalid"):
            accounts.load_blobs()
        assert len(list(tmp_path.glob("blobs.json.corrupt.*"))) == 1


class TestLiveCred:
    def test_live_cred_prefers_keychain_over_file(self, tmp_path, monkeypatch):
        monkeypatch.setattr(accounts, "CRED_FILE", tmp_path / ".credentials.json")
        accounts.CRED_FILE.write_text("FILE-BLOB")
        monkeypatch.setattr(accounts, "kc_read", lambda service, account=None: "KC-BLOB")
        assert accounts.live_cred() == ("KC-BLOB", "keychain")

    def test_live_cred_falls_back_to_file_then_none(self, tmp_path, monkeypatch):
        monkeypatch.setattr(accounts, "CRED_FILE", tmp_path / ".credentials.json")
        monkeypatch.setattr(accounts, "kc_read", lambda service, account=None: None)
        assert accounts.live_cred() == (None, None)
        accounts.CRED_FILE.write_text("FILE-BLOB")
        assert accounts.live_cred() == ("FILE-BLOB", "file")

    def test_capture_reads_the_keychain_source(self, tmp_path, monkeypatch):
        # cc refreshed into the keychain (file deleted): capture must still
        # attribute the live account without any profile fetch when unchanged.
        monkeypatch.setattr(accounts, "CRED_FILE", tmp_path / ".credentials.json")
        kc_blob = _live_blob("tok-kc")
        monkeypatch.setattr(accounts, "kc_read", lambda service, account=None: kc_blob)
        monkeypatch.setattr(accounts, "fetch_profile",
                            lambda tok: (_ for _ in ()).throw(AssertionError("no network")))
        blobs = {"accounts": {"gmail": {"blob": kc_blob}}}
        assert accounts.capture_live_to_blobs(blobs) == "gmail"



class TestLoadModeFable:
    def test_fable_round_trips(self, tmp_path, monkeypatch):
        monkeypatch.setattr(accounts, "MODE_PATH", tmp_path / "mode.json")
        accounts.save_mode("fable", None)
        assert accounts.load_mode() == {"mode": "fable", "label": None}

    def test_unknown_mode_defaults_to_auto(self, tmp_path, monkeypatch):
        p = tmp_path / "mode.json"
        p.write_text(json.dumps({"mode": "bogus", "label": None}))
        monkeypatch.setattr(accounts, "MODE_PATH", p)
        assert accounts.load_mode() == {"mode": "auto", "label": None}

    def test_v1_mode_migrates_without_changing_selection(self, tmp_path, monkeypatch):
        path = tmp_path / "mode.json"
        path.write_text(json.dumps({"mode": "fable", "label": None}))
        monkeypatch.setattr(accounts, "LOCK_PATH", tmp_path / "accounts.lock")
        monkeypatch.setattr(accounts, "MODE_PATH", path)
        monkeypatch.setattr(accounts, "PANE_PINS_PATH", tmp_path / "pane-pins")
        monkeypatch.setattr(accounts, "_lock_depth", 0)

        assert accounts.load_mode() == {"mode": "fable", "label": None}
        assert json.loads(path.read_text()) == {
            "version": 2,
            "mode": "fable",
            "label": None,
            "global_generation": 0,
        }


class TestPanePolicy:
    def _paths(self, tmp_path, monkeypatch):
        monkeypatch.setattr(accounts, "LOCK_PATH", tmp_path / "accounts.lock")
        monkeypatch.setattr(accounts, "BLOBS_PATH", tmp_path / "blobs.json")
        monkeypatch.setattr(accounts, "MODE_PATH", tmp_path / "mode.json")
        monkeypatch.setattr(accounts, "PANE_PINS_PATH", tmp_path / "pane-pins")
        monkeypatch.setattr(accounts, "PANE_SALT_PATH", tmp_path / "pane-salt")
        monkeypatch.setattr(accounts, "_lock_depth", 0)

    def test_identity_precedence_and_hashing(self, tmp_path, monkeypatch):
        self._paths(tmp_path, monkeypatch)
        env = {
            "TMUX": "/private/tmp/tmux-501/default,123,0",
            "TMUX_PANE": "%7",
            "ITERM_SESSION_ID": "w0t0p0:other",
        }
        key = accounts.pane_key(env=env)

        assert key == accounts.pane_key(env=env)
        assert len(key) == 64
        assert "/private/tmp" not in key
        assert "%7" not in key
        assert (accounts.PANE_SALT_PATH.stat().st_mode & 0o777) == 0o600

        changed_tmux = {**env, "TMUX_PANE": "%8"}
        assert accounts.pane_key(env=changed_tmux) != key

    @pytest.mark.parametrize(
        ("env", "prefix"),
        [
            ({"ITERM_SESSION_ID": "iterm", "TERM_SESSION_ID": "term"}, "iterm"),
            ({"TERM_SESSION_ID": "term", "WEZTERM_PANE": "9", "TERM_PROGRAM": "WezTerm"}, "term"),
            ({"WEZTERM_PANE": "9", "TERM_PROGRAM": "WezTerm"}, "wezterm"),
            ({"KITTY_WINDOW_ID": "4", "TERM": "xterm-kitty"}, "kitty"),
        ],
    )
    def test_identity_sources_are_ordered(self, env, prefix):
        material = accounts.pane_identity_material(env=env, tty_path=None, boot_id=None)
        assert material.decode().startswith(f"{prefix}:")

    def test_unverified_terminal_ids_and_no_tty_are_ambiguous(self):
        with pytest.raises(accounts.AccountsError, match="terminal pane"):
            accounts.pane_identity_material(
                env={"WEZTERM_PANE": "9", "KITTY_WINDOW_ID": "4"},
                tty_path=None,
                boot_id=None,
            )

    def test_pin_survives_relaunch_and_isolated_by_pane(self, tmp_path, monkeypatch):
        self._paths(tmp_path, monkeypatch)
        monkeypatch.setattr(accounts, "load_label_pairs", list)
        accounts.save_blobs({"accounts": {"work": {}}})
        monkeypatch.setattr(accounts, "pane_key", lambda env=None: "a" * 64)
        accounts.save_mode("auto", None)
        accounts.save_pane_pin("work")

        mode, generation = accounts.load_mode_snapshot()
        assert mode["mode"] == "set"
        assert mode["label"] == "work"
        assert mode["policy_scope"] == "pane"
        assert generation[0] == mode["global_generation"]

        monkeypatch.setattr(accounts, "pane_key", lambda env=None: "b" * 64)
        other_mode, _ = accounts.load_mode_snapshot()
        assert other_mode["mode"] == "auto"
        assert other_mode["policy_scope"] == "global"

    def test_global_change_invalidates_all_pins_and_increments_generation(
        self, tmp_path, monkeypatch
    ):
        self._paths(tmp_path, monkeypatch)
        accounts.save_mode("auto", None)
        first_generation = accounts.load_mode_snapshot()[0]["global_generation"]
        accounts.PANE_PINS_PATH.mkdir()
        for key in ("a" * 64, "b" * 64):
            accounts._write_0600(
                accounts.PANE_PINS_PATH / f"{key}.json",
                json.dumps({"version": 1, "label": "work", "base_global_generation": first_generation}),
            )

        accounts.save_mode("set", "work")

        mode, _ = accounts.load_mode_snapshot()
        assert mode["global_generation"] == first_generation + 1
        assert list(accounts.PANE_PINS_PATH.glob("*.json")) == []
        assert json.loads(accounts.MODE_PATH.read_text())["version"] == 2

    def test_pins_off_ignores_this_panes_pin(self, tmp_path, monkeypatch):
        self._paths(tmp_path, monkeypatch)
        monkeypatch.setattr(accounts, "load_label_pairs", list)
        accounts.save_blobs({"accounts": {"work": {}}})
        monkeypatch.setattr(accounts, "pane_key", lambda env=None: "a" * 64)
        accounts.save_mode("auto", None)
        accounts.save_pane_pin("work")
        _pins_off(tmp_path, monkeypatch)

        mode, generation = accounts.load_mode_snapshot()

        assert (mode["mode"], mode["label"], mode["policy_scope"]) == ("auto", None, "global")
        assert generation == (mode["global_generation"], None)

    def test_pins_off_reads_a_stored_set_as_auto(self, tmp_path, monkeypatch):
        self._paths(tmp_path, monkeypatch)
        accounts.save_mode("set", "work")
        _pins_off(tmp_path, monkeypatch)

        mode, _ = accounts.load_mode_snapshot()

        assert (mode["mode"], mode["label"]) == ("auto", None)

    @pytest.mark.parametrize(
        ("pins_setting", "reason"),
        [(_pins_off, "ACCOUNTS_PINS=0"), (_pins_unreadable, "could not read statusline.conf")],
    )
    def test_pins_off_refuses_a_pane_pin(self, tmp_path, monkeypatch, pins_setting, reason):
        self._paths(tmp_path, monkeypatch)
        pins_setting(tmp_path, monkeypatch)

        with pytest.raises(accounts.AccountsError, match=reason):
            accounts.cmd_pane_set(types.SimpleNamespace(label="work"))

        assert not accounts.PANE_PINS_PATH.exists()

    def test_pins_off_ignores_a_launch_pin(self, tmp_path, monkeypatch):
        self._paths(tmp_path, monkeypatch)
        monkeypatch.setenv("ACCOUNTS_PIN", "work")
        accounts.save_mode("auto", None)
        _pins_off(tmp_path, monkeypatch)

        _, pin, hard = accounts._route_preferences()

        assert (pin, hard) == (None, False)

    def test_pane_pin_precedes_legacy_launch_pin(self, monkeypatch):
        monkeypatch.setenv("ACCOUNTS_PIN", "legacy")
        monkeypatch.setattr(
            accounts,
            "load_mode",
            lambda: {"mode": "set", "label": "pane", "policy_scope": "pane"},
        )

        mode, pin, hard = accounts._route_preferences()

        assert mode["policy_scope"] == "pane"
        assert pin == "pane"
        assert hard is True


class TestStatuslineSnapshot:
    def _paths(self, tmp_path, monkeypatch):
        monkeypatch.setattr(accounts, "SNAPSHOT_PATH", tmp_path / "statusline-snapshot.json")
        monkeypatch.setattr(accounts, "MODE_PATH", tmp_path / "mode.json")
        monkeypatch.setattr(accounts, "RESETS_PATH", tmp_path / "account-resets.json")
        monkeypatch.setattr(accounts, "SESSION_LIMITS_PATH", tmp_path / "session-limits.json")
        monkeypatch.setattr(accounts, "PANE_PINS_PATH", tmp_path / "pane-pins")
        monkeypatch.setattr(accounts, "LOCK_PATH", tmp_path / "accounts.lock")
        monkeypatch.setattr(accounts, "_lock_depth", 0)

    def test_pins_off_publishes_a_stored_set_as_auto(self, tmp_path, monkeypatch):
        self._paths(tmp_path, monkeypatch)
        monkeypatch.setattr(accounts, "load_label_pairs", lambda: [("work", "w@example.com", None)])
        accounts.save_mode("set", "work")
        _pins_off(tmp_path, monkeypatch)

        snapshot = accounts.write_statusline_snapshot(
            {"accounts": {"work": {"blob": _live_blob("w"), "email": "w@example.com"}}}, error=None
        )

        assert (snapshot["mode"]["mode"], snapshot["mode"]["label"]) == ("auto", None)

    def test_schema_redaction_reset_semantics_and_hard_limit(self, tmp_path, monkeypatch):
        self._paths(tmp_path, monkeypatch)
        now = datetime(2026, 8, 25, 18, 0, tzinfo=timezone.utc)
        observed = (now - timedelta(hours=2)).timestamp()
        reset = (now - timedelta(hours=1)).isoformat()
        monkeypatch.setattr(accounts.time, "time", lambda: now.timestamp())
        monkeypatch.setattr(accounts, "now_utc", lambda: now)
        monkeypatch.setattr(accounts, "load_label_pairs", lambda: [("work", "secret@example.com", "org-secret")])
        monkeypatch.setattr(
            accounts,
            "load_session_leases",
            lambda now_ts=None: [{"label": "work"}, {"label": "blobs-only"}],
        )
        accounts.save_mode("auto", None)
        accounts.RESETS_PATH.write_text(json.dumps({
            "secret@example.com|org-secret": {
                "five_hour_pct": 74,
                "five_hour_reset": reset,
                "seven_day_pct": 22,
                "seven_day_reset": (now + timedelta(days=2)).isoformat(),
                "last_seen": observed,
                "scoped_limits": [
                    {"kind": "weekly_scoped", "label": "Model X", "used_pct": 31,
                     "resets_at": (now + timedelta(days=3)).isoformat()}
                ],
            }
        }))
        accounts.SESSION_LIMITS_PATH.write_text(json.dumps({
            "secret@example.com|org-secret": {"expires_at": now.timestamp() + 100}
        }))
        blobs = {"accounts": {"work": {
            "blob": _live_blob("token-secret"),
            "email": "secret@example.com",
            "org_uuid": "org-secret",
            "account_uuid": "account-secret",
        }, "blobs-only": {"blob": "credential-body"}}}

        snapshot = accounts.write_statusline_snapshot(blobs, error=None)
        encoded = accounts.SNAPSHOT_PATH.read_text()

        assert snapshot["version"] == 1
        assert snapshot["accounts"]["work"]["five_hour"] == {
            "used_pct": 100.0,
            "resets_at": reset,
            "observed_at": observed,
            "stale": False,
            "pending_reset": True,
        }
        assert snapshot["accounts"]["work"]["scoped"][0]["label"] == "Model X"
        assert snapshot["accounts"]["work"]["live_leases"] == 1
        assert snapshot["accounts"]["blobs-only"]["live_leases"] == 1
        for secret in ("token-secret", "secret@example.com", "org-secret", "account-secret"):
            assert secret not in encoded
        assert (accounts.SNAPSHOT_PATH.stat().st_mode & 0o777) == 0o600

    def test_the_snapshot_shows_a_reported_five_hour_figure_on_an_ultra_plan(self, tmp_path, monkeypatch):
        self._paths(tmp_path, monkeypatch)
        monkeypatch.setattr(accounts, "load_label_pairs", lambda: [("work", "w@x", "o1")])
        monkeypatch.setattr(accounts, "load_session_leases", lambda now_ts=None: [])
        accounts.save_mode("auto", None)
        accounts.RESETS_PATH.write_text(json.dumps({
            "w@x|o1": {"five_hour_pct": 12, "five_hour_reset": "2099-01-01T00:00:00+00:00",
                       "seven_day_pct": 54, "last_seen": time.time()},
        }))
        blobs = {"accounts": {"work": {
            "blob": _live_blob("w"), "email": "w@x", "org_uuid": "o1", "plan": "Ultra",
        }}}

        snapshot = accounts.write_statusline_snapshot(blobs, error=None)

        assert snapshot["accounts"]["work"]["five_hour"]["used_pct"] == 12.0

    def test_error_preserves_last_success(self, tmp_path, monkeypatch):
        self._paths(tmp_path, monkeypatch)
        monkeypatch.setattr(accounts, "load_label_pairs", list)
        monkeypatch.setattr(accounts, "load_session_leases", lambda now_ts=None: [])
        moments = iter([100.0, 200.0])
        monkeypatch.setattr(accounts.time, "time", lambda: next(moments))
        accounts.save_mode("auto", None)

        accounts.write_statusline_snapshot({"accounts": {}}, error=None)
        failed = accounts.write_statusline_snapshot({"accounts": {}}, error="RuntimeError")

        assert failed["generated_at"] == 200.0
        assert failed["health"] == {"last_success_at": 100.0, "error": "RuntimeError"}


class TestWatch:
    def test_rejects_nonpositive_interval(self):
        parser = accounts.build_parser()
        with pytest.raises(SystemExit):
            parser.parse_args(["watch", "--interval", "0"])

    def test_singleton_and_clean_ctrl_c(self, tmp_path, monkeypatch, capsys):
        monkeypatch.setattr(accounts, "WATCH_LOCK_PATH", tmp_path / "watch.lock")
        calls = []
        monkeypatch.setattr(
            accounts,
            "poll_and_write_snapshot",
            lambda *, collector_locked=False: calls.append(collector_locked) or 1,
        )
        monkeypatch.setattr(accounts.time, "sleep", lambda _seconds: (_ for _ in ()).throw(KeyboardInterrupt))

        accounts.cmd_watch(types.SimpleNamespace(interval=10.0))

        assert calls == [True]
        assert "stopped" in capsys.readouterr().out
        with accounts.watch_lock():
            with pytest.raises(accounts.AccountsError, match="already running"):
                with accounts.watch_lock():
                    pass

    def test_failed_poll_writes_error_health_without_repolling(self, monkeypatch):
        blobs = {"accounts": {}}
        polls = []
        snapshots = []
        monkeypatch.setattr(accounts, "locked", lambda blocking=True: nullcontext())
        monkeypatch.setattr(accounts, "load_blobs", lambda: blobs)
        monkeypatch.setattr(accounts, "sync_profile_credentials", lambda *_args, **_kwargs: set())
        monkeypatch.setattr(accounts, "refresh_dormant_profiles", lambda: 0)
        monkeypatch.setattr(accounts, "shared_snapshot_enabled", lambda: True)

        def fail_poll(_blobs):
            polls.append(True)
            raise RuntimeError("secret credential body")

        monkeypatch.setattr(accounts, "poll_blobs_usage", fail_poll)
        monkeypatch.setattr(
            accounts,
            "write_statusline_snapshot",
            lambda value, error: snapshots.append((value, error)),
        )

        with pytest.raises(RuntimeError):
            accounts.poll_and_write_snapshot(collector_locked=True)

        assert polls == [True]
        assert snapshots == [(blobs, "RuntimeError")]

    def test_failed_poll_still_pulls_remote_boards_and_lane_prs(self, monkeypatch):
        pulls = []
        monkeypatch.setattr(accounts, "locked", lambda blocking=True: nullcontext())
        monkeypatch.setattr(accounts, "load_blobs", lambda: {"accounts": {}})
        monkeypatch.setattr(accounts, "sync_profile_credentials", lambda *_args, **_kwargs: set())
        monkeypatch.setattr(accounts, "refresh_dormant_profiles", lambda: 0)
        monkeypatch.setattr(accounts, "shared_snapshot_enabled", lambda: False)
        monkeypatch.setattr(
            accounts,
            "poll_blobs_usage",
            lambda _blobs: (_ for _ in ()).throw(accounts.AccountsError("usage poll failed for 5 account(s)")),
        )
        monkeypatch.setattr(accounts.remote_boards, "refresh_all", lambda conf_var: pulls.append(conf_var))
        monkeypatch.setattr(accounts.lane_ownership, "refresh_if_due", lambda now: pulls.append("lane prs"))

        with pytest.raises(accounts.AccountsError):
            accounts.poll_and_write_snapshot(collector_locked=True)

        assert pulls == [accounts._conf_var, "lane prs"]

    def test_snapshot_is_not_written_without_opt_in(self, monkeypatch):
        blobs = {"accounts": {}}
        snapshots = []
        monkeypatch.setattr(accounts, "locked", lambda blocking=True: nullcontext())
        monkeypatch.setattr(accounts, "load_blobs", lambda: blobs)
        monkeypatch.setattr(accounts, "sync_profile_credentials", lambda *_args, **_kwargs: set())
        monkeypatch.setattr(accounts, "refresh_dormant_profiles", lambda: 0)
        monkeypatch.setattr(accounts, "poll_blobs_usage", lambda _blobs: 0)
        monkeypatch.setattr(accounts, "shared_snapshot_enabled", lambda: False)
        monkeypatch.setattr(
            accounts,
            "write_statusline_snapshot",
            lambda *_args, **_kwargs: snapshots.append(True),
        )

        assert accounts.poll_and_write_snapshot(collector_locked=True) == 0
        assert snapshots == []


class TestFableEligible:
    def test_fable_just_under_full_is_eligible(self):
        assert accounts.fable_eligible(100.0, 100.0, 99.0) is True

    def test_fable_none_ineligible(self):
        assert accounts.fable_eligible(10.0, 10.0, None) is False

    @pytest.mark.parametrize("fable", [100.0, 101.0])
    def test_full_fable_window_is_ineligible(self, fable):
        assert accounts.fable_eligible(10.0, 10.0, fable) is False

    @pytest.mark.parametrize(
        ("five_hour", "seven_day"),
        [(None, None), (100.0, 10.0), (10.0, 100.0)],
    )
    def test_general_windows_do_not_affect_fable_eligibility(
        self,
        five_hour,
        seven_day,
    ):
        assert accounts.fable_eligible(five_hour, seven_day, 10.0) is True


class TestBindingPct:
    def test_worst_axis_wins(self):
        assert accounts.binding_pct(21.0, 92.0, 12.0) == 92.0

    def test_none_axes_ignored(self):
        assert accounts.binding_pct(30.0, None) == 30.0

    def test_all_none_sorts_last(self):
        assert accounts.binding_pct(None, None) == float("inf")


class TestPickEnvFable:
    NOW = 1_784_000_000.0
    VAULT = {"tokens": {
        "alpha": {"token": "sk-alpha", "expires_at": NOW + 1000},
        "bravo": {"token": "sk-bravo", "expires_at": NOW + 1000},
        "charlie": {"token": "sk-charlie", "expires_at": NOW + 1000},
    }}

    def test_fable_first_orders_eligible_by_fable_utilization(self):
        rows = [accounts_row("alpha", 10.0, fable=80.0),
                accounts_row("bravo", 50.0, fable=10.0),
                accounts_row("charlie", 20.0, fable=40.0)]
        assert [r["label"] for r in accounts._fable_first(rows)] == ["bravo", "charlie", "alpha"]

    def test_equal_binding_breaks_on_fable(self):
        # Both bind at 50 (their 5h); the fresher fable axis wins the tie.
        rows = [accounts_row("A", 50.0, fable=40.0, seven_day=10.0),
                accounts_row("B", 50.0, fable=20.0, seven_day=10.0)]
        assert [r["label"] for r in accounts._fable_first(rows)] == ["B", "A"]

    def test_lowest_fable_wins_when_rate_windows_are_usable(self):
        rows = [accounts_row("alpha", 21.0, fable=12.0, seven_day=79.0),
                accounts_row("bravo", 30.0, fable=19.0, seven_day=19.0)]
        assert accounts.pick_profile_route(
            accounts._fable_first(rows),
            set(),
            None,
            require_fable=True,
        ) == "alpha"

    def test_prefers_fable_over_headroom(self):
        rows = [accounts_row("alpha", 5.0, fable=100.0), accounts_row("bravo", 50.0, fable=10.0)]
        picked = accounts.pick_route(accounts._fable_first(rows), self.VAULT, set(), self.NOW, None)
        assert picked == ("bravo", "sk-bravo")

    def test_falls_back_to_headroom_when_none_eligible(self):
        rows = [accounts_row("alpha", 5.0, fable=100.0), accounts_row("bravo", 50.0, fable=100.0)]
        picked = accounts.pick_route(accounts._fable_first(rows), self.VAULT, set(), self.NOW, None)
        assert picked == ("alpha", "sk-alpha")

    def test_skips_eligible_without_token(self):
        vault = {"tokens": {"bravo": {"token": "sk-bravo", "expires_at": self.NOW + 1000}}}
        rows = [accounts_row("alpha", 20.0, fable=10.0), accounts_row("bravo", 30.0, fable=40.0)]
        picked = accounts.pick_route(accounts._fable_first(rows), vault, set(), self.NOW, None)
        assert picked == ("bravo", "sk-bravo")

    def test_weekly_ceiling_does_not_hide_fable_headroom(self):
        rows = [accounts_row("alpha", 0.0, fable=8.0, seven_day=100.0),
                accounts_row("bravo", 34.0, fable=41.0, seven_day=52.0)]
        picked = accounts.pick_route(accounts._fable_first(rows), self.VAULT, set(), self.NOW, None)
        assert picked == ("alpha", "sk-alpha")


class TestRouteRowsStale:
    def test_stale_flag_sourced_from_last_seen(self, monkeypatch):
        now = 2_000_000_000.0
        monkeypatch.setattr(accounts, "load_resets", lambda: {
            "fresh@x|o1": {"five_hour_pct": 10.0, "last_seen": now - 60},
            "old@x|o2": {"five_hour_pct": 20.0, "last_seen": now - accounts.STALE_AFTER_S - 1},
        })
        blobs = {"accounts": {
            "fresh": {"blob": _live_blob("f"), "email": "fresh@x", "org_uuid": "o1"},
            "old": {"blob": _live_blob("o"), "email": "old@x", "org_uuid": "o2"},
        }}
        rows = accounts.route_rows(blobs, None, now)
        by_label = {r["label"]: r for r in rows}
        assert by_label["fresh"]["stale"] is False
        assert by_label["old"]["stale"] is True

    def test_missing_last_seen_is_stale(self, monkeypatch):
        monkeypatch.setattr(accounts, "load_resets", lambda: {})
        blobs = {"accounts": {"gmail": {"blob": _live_blob("g"), "email": "g@x", "org_uuid": "o1"}}}
        rows = accounts.route_rows(blobs, None, time.time())
        assert rows[0]["stale"] is True


class TestCmdPickEnv:
    """The shell hook emits an isolated native subscription profile."""

    RESET_ENV = (
        "unset CLAUDE_CODE_OAUTH_TOKEN\n"
        "unset CLAUDE_CONFIG_DIR\n"
        "unset ACCOUNTS_ROUTED_LABEL\n"
        "unset ACCOUNTS_ROUTED_EMAIL\n"
        "unset ACCOUNTS_ROUTED_ORG_UUID\n"
    )

    def _wire(
        self,
        tmp_path,
        monkeypatch,
        blobs,
        *,
        resets=None,
        excludes=frozenset(),
        mode="auto",
        mode_label=None,
    ):
        now = time.time()
        resets = {
            key: {"last_seen": now, **row}
            for key, row in (resets or {}).items()
        }
        monkeypatch.setattr(accounts, "load_blobs", lambda: {"accounts": blobs})
        monkeypatch.setattr(accounts, "load_resets", lambda: resets)
        monkeypatch.setattr(accounts, "excluded_labels", lambda: set(excludes))
        monkeypatch.setattr(accounts, "load_mode", lambda: {"mode": mode, "label": mode_label})
        monkeypatch.setattr(accounts, "PROFILES_PATH", tmp_path / "profiles")
        monkeypatch.setattr(accounts, "CLAUDE_HOME", tmp_path / "claude")
        monkeypatch.setattr(accounts, "CLAUDE_STATE_PATH", tmp_path / ".claude.json")
        monkeypatch.setattr(accounts, "LOCK_PATH", tmp_path / "accounts.lock")
        monkeypatch.setattr(accounts, "_lock_depth", 0)
        accounts.CLAUDE_HOME.mkdir()
        accounts.CLAUDE_STATE_PATH.write_text('{"hasCompletedOnboarding": true}')
        monkeypatch.delenv("ACCOUNTS_PIN", raising=False)

    def test_roster_from_blobs_store(self, tmp_path, monkeypatch, capsys):
        blobs = {
            "gmail": {"blob": _live_blob("g"), "email": "g@x", "org_uuid": "o1"},
            "work": {"blob": _live_blob("w"), "email": "w@x", "org_uuid": "o2"},
        }
        resets = {
            "g@x|o1": {"five_hour_pct": 60.0, "seven_day_pct": 20.0},
            "w@x|o2": {"five_hour_pct": 10.0, "seven_day_pct": 20.0},
        }
        self._wire(tmp_path, monkeypatch, blobs, resets=resets)
        accounts.cmd_pick_env(types.SimpleNamespace())
        out = capsys.readouterr().out
        assert "export CLAUDE_CODE_OAUTH_TOKEN" not in out
        assert f"export CLAUDE_CONFIG_DIR={tmp_path / 'profiles' / 'work'}" in out
        assert "export ACCOUNTS_ROUTED_LABEL=work" in out
        assert "export ACCOUNTS_ROUTED_EMAIL=w@x" in out

    def test_excluded_label_respected(self, tmp_path, monkeypatch, capsys):
        blobs = {"gmail": {"blob": _live_blob("g"), "email": "g@x", "org_uuid": "o1"}}
        resets = {"g@x|o1": {"five_hour_pct": 1.0, "seven_day_pct": 1.0}}
        self._wire(tmp_path, monkeypatch, blobs, resets=resets, excludes={"gmail"})
        accounts.cmd_pick_env(types.SimpleNamespace())
        assert capsys.readouterr().out == self.RESET_ENV

    def test_pin_falls_back_when_near_quota(self, tmp_path, monkeypatch, capsys):
        blobs = {
            "gmail": {"blob": _live_blob("g"), "email": "g@x", "org_uuid": "o1"},
            "work": {"blob": _live_blob("w"), "email": "w@x", "org_uuid": "o2"},
        }
        resets = {
            "g@x|o1": {"five_hour_pct": 5.0, "seven_day_pct": 5.0},
            "w@x|o2": {"five_hour_pct": 90.0, "seven_day_pct": 90.0},
        }
        self._wire(tmp_path, monkeypatch, blobs, resets=resets)
        monkeypatch.setenv("ACCOUNTS_PIN", "work")
        accounts.cmd_pick_env(types.SimpleNamespace())
        out = capsys.readouterr().out
        assert "export ACCOUNTS_ROUTED_LABEL=gmail" in out

    def test_set_mode_ignores_quota_and_exclusions(self, tmp_path, monkeypatch, capsys):
        blobs = {
            "gmail": {"blob": _live_blob("g"), "email": "g@x", "org_uuid": "o1"},
            "work": {"blob": _live_blob("w"), "email": "w@x", "org_uuid": "o2"},
        }
        resets = {
            "g@x|o1": {"five_hour_pct": 5.0, "seven_day_pct": 5.0},
            "w@x|o2": {"five_hour_pct": 90.0, "seven_day_pct": 90.0},
        }
        self._wire(
            tmp_path,
            monkeypatch,
            blobs,
            resets=resets,
            excludes={"work"},
            mode="set",
            mode_label="work",
        )
        accounts.cmd_pick_env(types.SimpleNamespace())
        assert "export ACCOUNTS_ROUTED_LABEL=work" in capsys.readouterr().out

    def test_expired_blob_filtered(self, tmp_path, monkeypatch, capsys):
        blobs = {"gmail": {"blob": _live_blob("g", future_ms=1_000_000_000_000),  # 2001, past
                           "email": "g@x", "org_uuid": "o1"}}
        self._wire(tmp_path, monkeypatch, blobs)
        accounts.cmd_pick_env(types.SimpleNamespace())
        assert capsys.readouterr().out == self.RESET_ENV

    def test_no_minted_setup_token_is_required(self, tmp_path, monkeypatch, capsys):
        blobs = {"gmail": {"blob": _live_blob("g"), "email": "g@x", "org_uuid": "o1"}}
        resets = {"g@x|o1": {"five_hour_pct": 1.0, "seven_day_pct": 1.0}}
        self._wire(tmp_path, monkeypatch, blobs, resets=resets)
        accounts.cmd_pick_env(types.SimpleNamespace())
        assert "export ACCOUNTS_ROUTED_LABEL=gmail" in capsys.readouterr().out

    def test_profile_creation_holds_accounts_lock(self, tmp_path, monkeypatch, capsys):
        blobs = {"gmail": {"blob": _live_blob("g"), "email": "g@x", "org_uuid": "o1"}}
        resets = {"g@x|o1": {"five_hour_pct": 1.0, "seven_day_pct": 1.0}}
        self._wire(tmp_path, monkeypatch, blobs, resets=resets)
        original = accounts.ensure_native_profile

        def checked_ensure(label, entry):
            assert accounts._lock_depth == 1
            return original(label, entry)

        monkeypatch.setattr(accounts, "ensure_native_profile", checked_ensure)
        accounts.cmd_pick_env(types.SimpleNamespace())

        assert "export ACCOUNTS_ROUTED_LABEL=gmail" in capsys.readouterr().out

    def test_persists_claude_rotated_profile_credential(self, tmp_path, monkeypatch, capsys):
        old = _live_blob("old")
        new = _live_blob("new")
        blobs = {"gmail": {"blob": old, "email": "g@x", "org_uuid": "o1"}}
        resets = {"g@x|o1": {"five_hour_pct": 1.0, "seven_day_pct": 1.0}}
        self._wire(tmp_path, monkeypatch, blobs, resets=resets)
        profile = accounts.ensure_native_profile("gmail", blobs["gmail"])
        accounts._write_0600(profile / ".credentials.json", new)
        saved = []
        monkeypatch.setattr(accounts, "save_blobs", lambda value: saved.append(value))
        monkeypatch.setattr(
            accounts,
            "fetch_profile",
            lambda token: {
                "account": {"email": "g@x"},
                "organization": {"uuid": "o1"},
            },
        )

        accounts.cmd_pick_env(types.SimpleNamespace())

        assert saved[-1]["accounts"]["gmail"]["blob"] == new
        assert "export ACCOUNTS_ROUTED_LABEL=gmail" in capsys.readouterr().out

    def test_unverified_profile_is_not_exported(self, tmp_path, monkeypatch, capsys):
        old = _live_blob("old")
        new = _live_blob("new")
        blobs = {
            "gmail": {
                "blob": old,
                "email": "g@x",
                "org_uuid": "o1",
            }
        }
        resets = {"g@x|o1": {"five_hour_pct": 1.0, "seven_day_pct": 1.0}}
        self._wire(tmp_path, monkeypatch, blobs, resets=resets)
        profile = accounts.ensure_native_profile("gmail", blobs["gmail"])
        accounts._write_0600(profile / ".credentials.json", new)
        monkeypatch.setattr(accounts, "fetch_profile", lambda token: None)

        accounts.cmd_pick_env(types.SimpleNamespace())

        assert capsys.readouterr().out == self.RESET_ENV
        assert (profile / ".credentials.json").read_text() == new

    def test_save_failure_fails_closed(self, tmp_path, monkeypatch, capsys):
        old = _live_blob("old")
        new = _live_blob("new")
        blobs = {
            "gmail": {
                "blob": old,
                "email": "g@x",
                "org_uuid": "o1",
            }
        }
        resets = {"g@x|o1": {"five_hour_pct": 1.0, "seven_day_pct": 1.0}}
        self._wire(tmp_path, monkeypatch, blobs, resets=resets)
        profile = accounts.ensure_native_profile("gmail", blobs["gmail"])
        accounts._write_0600(profile / ".credentials.json", new)
        monkeypatch.setattr(
            accounts,
            "fetch_profile",
            lambda token: {
                "account": {"email": "g@x"},
                "organization": {"uuid": "o1"},
            },
        )
        monkeypatch.setattr(
            accounts,
            "save_blobs",
            lambda value: (_ for _ in ()).throw(OSError("disk full")),
        )

        accounts.cmd_pick_env(types.SimpleNamespace())

        assert capsys.readouterr().out == self.RESET_ENV

    def test_internal_exception_clears_inherited_routing(self, monkeypatch, capsys):
        monkeypatch.setattr(accounts, "load_blobs",
                            lambda: (_ for _ in ()).throw(RuntimeError("boom")))
        accounts.cmd_pick_env(types.SimpleNamespace())
        assert capsys.readouterr().out == self.RESET_ENV

    def test_fable_mode_uses_flat_row_shape(self, tmp_path, monkeypatch, capsys):
        blobs = {
            "gmail": {"blob": _live_blob("g"), "email": "g@x", "org_uuid": "o1"},
            "alumni": {"blob": _live_blob("b"), "email": "b@x", "org_uuid": "o2"},
        }
        resets = {
            "g@x|o1": {"five_hour_pct": 5.0, "seven_day_pct": 5.0, "fable_pct": 90.0},
            "b@x|o2": {"five_hour_pct": 50.0, "seven_day_pct": 50.0, "fable_pct": 10.0},
        }
        self._wire(tmp_path, monkeypatch, blobs, resets=resets, mode="fable")
        accounts.cmd_pick_env(types.SimpleNamespace())
        out = capsys.readouterr().out
        assert "export ACCOUNTS_ROUTED_LABEL=alumni" in out


class TestCmdLs:
    """The blobs-based board: same visual contract as the old vault board
    (marker, staleness, EXPIRED flag, footnotes), rebuilt from route_rows."""

    def _wire(
        self,
        monkeypatch,
        blobs,
        *,
        resets=None,
        active=None,
        excludes=frozenset(),
        blocked=frozenset(),
    ):
        monkeypatch.setattr(accounts, "locked", lambda blocking=True: nullcontext())
        monkeypatch.setattr(accounts, "load_blobs", lambda: {"accounts": blobs})
        monkeypatch.setattr(accounts, "capture_live_to_blobs", lambda b: active)
        monkeypatch.setattr(accounts, "sync_profile_credentials", lambda b, persist: set(blocked))
        monkeypatch.setattr(accounts, "load_resets", lambda: resets or {})
        monkeypatch.setattr(accounts, "excluded_labels", lambda: set(excludes))

    def test_empty_store_prints_login_onboarding_not_enroll(self, monkeypatch, capsys):
        self._wire(monkeypatch, {})
        accounts.cmd_ls(types.SimpleNamespace())
        out = capsys.readouterr().out
        assert "enroll" not in out
        assert "vault" not in out.lower()
        assert "/login" in out

    def test_renders_header_and_account(self, monkeypatch, capsys):
        blobs = {"gmail": {"blob": _live_blob("g"), "email": "g@x", "org_uuid": "o1"}}
        resets = {"g@x|o1": {"five_hour_pct": 12.0, "seven_day_pct": 3.0, "fable_pct": 7.0}}
        self._wire(monkeypatch, blobs, resets=resets, active="gmail")
        accounts.cmd_ls(types.SimpleNamespace())
        out = capsys.readouterr().out
        assert "label" in out and "email" in out and "5h" in out and "7d" in out and "fable" in out
        assert "gmail" in out
        assert "* gmail" not in out
        assert "g@x" in out
        assert "12%" in out and "3%" in out and "7%" in out

    def test_expired_row_flagged_and_sorted_last(self, monkeypatch, capsys):
        blobs = {
            "dead": {"blob": _live_blob("d", future_ms=1_000_000_000_000), "email": "d@x", "org_uuid": "o1"},
            "gmail": {"blob": _live_blob("g"), "email": "g@x", "org_uuid": "o2"},
        }
        resets = {"d@x|o1": {"five_hour_pct": 1.0}, "g@x|o2": {"five_hour_pct": 50.0}}
        self._wire(monkeypatch, blobs, resets=resets)
        accounts.cmd_ls(types.SimpleNamespace())
        out = capsys.readouterr().out
        assert "EXPIRED" in out
        # dead has the lower 5h% (1 < 50) but must sort AFTER gmail (expired-last)
        assert out.index("gmail") < out.index("dead")

    def test_excluded_label_flagged(self, monkeypatch, capsys):
        blobs = {"gmail": {"blob": _live_blob("g"), "email": "g@x", "org_uuid": "o1"}}
        self._wire(monkeypatch, blobs, resets={"g@x|o1": {"five_hour_pct": 1.0}}, excludes={"gmail"})
        accounts.cmd_ls(types.SimpleNamespace())
        assert "[excluded]" in capsys.readouterr().out

    def test_unverified_label_flagged(self, monkeypatch, capsys):
        blobs = {"gmail": {"blob": _live_blob("g"), "email": "g@x", "org_uuid": "o1"}}
        self._wire(
            monkeypatch,
            blobs,
            resets={"g@x|o1": {"five_hour_pct": 1.0}},
            blocked={"gmail"},
        )
        accounts.cmd_ls(types.SimpleNamespace())
        assert "[unverified]" in capsys.readouterr().out

    def test_stale_row_marked(self, monkeypatch, capsys):
        stale_seen = time.time() - accounts.STALE_AFTER_S - 60
        blobs = {"gmail": {"blob": _live_blob("g"), "email": "g@x", "org_uuid": "o1"}}
        resets = {"g@x|o1": {"five_hour_pct": 20.0, "last_seen": stale_seen}}
        self._wire(monkeypatch, blobs, resets=resets)
        accounts.cmd_ls(types.SimpleNamespace())
        assert "20%~" in capsys.readouterr().out
    def test_footnotes_present(self, monkeypatch, capsys):
        blobs = {"gmail": {"blob": _live_blob("g"), "email": "g@x", "org_uuid": "o1"}}
        self._wire(monkeypatch, blobs, resets={"g@x|o1": {"five_hour_pct": 1.0}})
        accounts.cmd_ls(types.SimpleNamespace())
        out = capsys.readouterr().out
        assert "since that account was polled" in out
        assert "reset-aware; sorted best-first" in out

    def test_expired_footnote_wording_is_not_legacy_vault(self, monkeypatch, capsys):
        blobs = {"gmail": {"blob": _live_blob("g", future_ms=1_000_000_000_000),
                           "email": "g@x", "org_uuid": "o1"}}
        self._wire(monkeypatch, blobs, resets={"g@x|o1": {"five_hour_pct": 1.0}})
        accounts.cmd_ls(types.SimpleNamespace())
        out = capsys.readouterr().out
        assert "EXPIRED = stored refresh token dead" in out
        assert "vaulted" not in out


class TestStatuslineAccountBoard:
    def test_session_limit_markers_cap_only_the_matching_column(self, tmp_path):
        repo = Path(__file__).resolve().parent.parent
        home = tmp_path / "home"
        claude_dir = home / ".claude"
        accounts_dir = home / ".accounts"
        claude_dir.mkdir(parents=True)
        accounts_dir.mkdir()
        (claude_dir / "statusline.conf").write_text(
            'SHOW_ACCOUNT_RESETS=1\n'
            'MAX_COLS=200\n'
            'ACCOUNT_LABELS="current:current@example.com|current-org '
            'fable-only:fable@example.com|fable-org '
            'session-only:session@example.com|session-org"\n'
        )
        now = time.time()
        (claude_dir / "account-resets.json").write_text(
            json.dumps(
                {
                    "current@example.com|current-org": {
                        "email": "current@example.com",
                        "org_uuid": "current-org",
                        "five_hour_pct": 1,
                        "seven_day_pct": 2,
                        "fable_pct": 3,
                        "last_seen": now,
                    },
                    "fable@example.com|fable-org": {
                        "email": "fable@example.com",
                        "org_uuid": "fable-org",
                        "five_hour_pct": 12,
                        "seven_day_pct": 34,
                        "fable_pct": 56,
                        "last_seen": now,
                    },
                    "session@example.com|session-org": {
                        "email": "session@example.com",
                        "org_uuid": "session-org",
                        "five_hour_pct": 23,
                        "seven_day_pct": 45,
                        "fable_pct": 67,
                        "last_seen": now,
                    },
                }
            )
        )
        (accounts_dir / "session-limits.json").write_text(
            json.dumps(
                {
                    "fable@example.com|fable-org|fable": {
                        "expires_at": now + 3600,
                    },
                    "session@example.com|session-org": {
                        "expires_at": now + 3600,
                    },
                }
            )
        )
        project = tmp_path / "project"
        project.mkdir()
        fixture = json.loads((repo / "test/fixtures/input.json").read_text())
        fixture["workspace"]["current_dir"] = str(project)
        script = tmp_path / "statusline.sh"
        script.write_text(
            (repo / "bin/statusline.sh")
            .read_text()
            .replace("/tmp/claude", str(tmp_path / "cache"))
        )
        env = os.environ.copy()
        env.update(
            {
                "HOME": str(home),
                "TZ": "UTC",
                "ACCOUNTS_ROUTED_LABEL": "current",
                "ACCOUNTS_ROUTED_EMAIL": "current@example.com",
                "ACCOUNTS_ROUTED_ORG_UUID": "current-org",
            }
        )
        env.pop("CLAUDE_CONFIG_DIR", None)

        result = subprocess.run(
            ["bash", str(script)],
            input=json.dumps(fixture),
            text=True,
            capture_output=True,
            env=env,
            check=True,
        )

        rendered = re.sub(r"\x1b\[[0-9;]*m", "", result.stdout)
        fable_row = next(
            line for line in rendered.splitlines() if "Fable-only" in line
        )
        session_row = next(
            line for line in rendered.splitlines() if "Session-only" in line
        )
        assert re.search(r"Fable-only\s+12%.*34%\s+100%", fable_row)
        assert re.search(r"Session-only\s+100%.*45%\s+67%", session_row)

    def _render_reset_row(self, tmp_path, last_seen, reset_ago=3600):
        repo = Path(__file__).resolve().parent.parent
        home = tmp_path / "home"
        claude_dir = home / ".claude"
        claude_dir.mkdir(parents=True)
        (claude_dir / "statusline.conf").write_text(
            'SHOW_ACCOUNT_RESETS=1\n'
            'MAX_COLS=200\n'
            'ACCOUNT_LABELS="current:current@example.com|current-org '
            'forced:forced@example.com|forced-org"\n'
        )
        now = int(time.time())
        resets = {
            "current@example.com|current-org": {
                "email": "current@example.com",
                "org_uuid": "current-org",
                "five_hour_pct": 1,
                "seven_day_pct": 1,
                "last_seen": now,
            },
            "forced@example.com|forced-org": {
                "email": "forced@example.com",
                "org_uuid": "forced-org",
                "five_hour_pct": 100,
                "five_hour_reset": datetime.fromtimestamp(
                    now - reset_ago, tz=timezone.utc
                ).isoformat(),
                "seven_day_pct": 30,
                "last_seen": last_seen,
            },
        }
        (claude_dir / "account-resets.json").write_text(json.dumps(resets))
        project = tmp_path / "project"
        project.mkdir()
        fixture = json.loads((repo / "test/fixtures/input.json").read_text())
        fixture["workspace"]["current_dir"] = str(project)
        script = tmp_path / "statusline.sh"
        script.write_text(
            (repo / "bin/statusline.sh")
            .read_text()
            .replace("/tmp/claude", str(tmp_path / "cache"))
        )
        env = os.environ.copy()
        env.update(
            {
                "HOME": str(home),
                "TZ": "UTC",
                "ACCOUNTS_ROUTED_LABEL": "current",
                "ACCOUNTS_ROUTED_EMAIL": "current@example.com",
                "ACCOUNTS_ROUTED_ORG_UUID": "current-org",
            }
        )
        env.pop("CLAUDE_CONFIG_DIR", None)
        result = subprocess.run(
            ["bash", str(script)],
            input=json.dumps(fixture),
            text=True,
            capture_output=True,
            env=env,
            check=True,
        )
        rendered = re.sub(r"\x1b\[[0-9;]*m", "", result.stdout)
        return next(line for line in rendered.splitlines() if "Forced" in line)

    @pytest.mark.parametrize(
        ("mode", "max_week", "best"),
        [
            ("auto", 65, "Maxed"),
            # Past its weekly ceiling the max account loses its place, and Fable use decides.
            ("fable", 92, "Team"),
        ],
    )
    def test_best_next_follows_the_route_order_to_a_week_only_max_account(
        self, tmp_path, mode, max_week, best
    ):
        repo = Path(__file__).resolve().parent.parent
        home = tmp_path / "home"
        claude_dir = home / ".claude"
        claude_dir.mkdir(parents=True)
        (home / ".accounts").mkdir()
        (home / ".accounts" / "mode.json").write_text(json.dumps({"mode": mode}))
        (claude_dir / "statusline.conf").write_text(
            'SHOW_ACCOUNT_RESETS=1\n'
            'MAX_COLS=200\n'
            'ACCOUNT_LABELS="current:current@example.com|current-org '
            'team:team@example.com|team-org maxed:maxed@example.com|maxed-org"\n'
            'ACCOUNTS_ROUTE_ORDER="max*"\n'
        )
        now = int(time.time())
        (claude_dir / "account-resets.json").write_text(
            json.dumps(
                {
                    "current@example.com|current-org": {
                        "email": "current@example.com",
                        "org_uuid": "current-org",
                        "five_hour_pct": 75,
                        "seven_day_pct": 30,
                        "last_seen": now,
                    },
                    "team@example.com|team-org": {
                        "email": "team@example.com",
                        "org_uuid": "team-org",
                        "five_hour_pct": 10,
                        "seven_day_pct": 60,
                        "fable_pct": 10,
                        "last_seen": now,
                    },
                    # A max plan reports no five-hour figure; only its week limits it.
                    "maxed@example.com|maxed-org": {
                        "email": "maxed@example.com",
                        "org_uuid": "maxed-org",
                        "five_hour_pct": None,
                        "seven_day_pct": max_week,
                        "fable_pct": 50,
                        "last_seen": now,
                    },
                }
            )
        )
        project = tmp_path / "project"
        project.mkdir()
        fixture = json.loads((repo / "test/fixtures/input.json").read_text())
        fixture["workspace"]["current_dir"] = str(project)
        fixture["rate_limits"] = {
            "five_hour": {"used_percentage": 75, "resets_at": now + 3600},
            "seven_day": {"used_percentage": 30, "resets_at": now + 86400},
        }
        script = tmp_path / "statusline.sh"
        script.write_text(
            (repo / "bin/statusline.sh")
            .read_text()
            .replace("/tmp/claude", str(tmp_path / "cache"))
        )
        env = os.environ.copy()
        env.update(
            {
                "HOME": str(home),
                "TZ": "UTC",
                "ACCOUNTS_ROUTED_LABEL": "current",
                "ACCOUNTS_ROUTED_EMAIL": "current@example.com",
                "ACCOUNTS_ROUTED_ORG_UUID": "current-org",
            }
        )
        env.pop("CLAUDE_CONFIG_DIR", None)
        result = subprocess.run(
            ["bash", str(script)],
            input=json.dumps(fixture),
            text=True,
            capture_output=True,
            env=env,
            check=True,
        )
        rendered = re.sub(r"\x1b\[[0-9;]*m", "", result.stdout)
        marked = [line for line in rendered.splitlines() if "✓ best next" in line]

        assert len(marked) == 1 and best in marked[0], rendered

    def test_unconfirmed_reset_keeps_last_confirmed_utilization(self, tmp_path):
        row = self._render_reset_row(tmp_path, int(time.time()) - 7200)

        assert re.search(r"Forced\s+100%(?:\s|$)", row)
        assert "reset pending" in row

    def test_a_window_just_reset_shows_empty_as_the_router_reads_it(self, tmp_path):
        row = self._render_reset_row(tmp_path, int(time.time()) - 120, reset_ago=60)

        assert re.search(r"Forced\s+0%(?:\s|$)", row)

    def test_post_reset_poll_confirms_empty_window(self, tmp_path):
        row = self._render_reset_row(tmp_path, int(time.time()) - 1800)

        assert re.search(r"Forced\s+0%(?:\s|$)", row)
        assert "reset pending" not in row

    def test_fresher_account_ledger_replaces_stale_usage_cache(self, tmp_path):
        repo = Path(__file__).resolve().parent.parent
        now = int(time.time())
        home = tmp_path / "home"
        claude_dir = home / ".claude"
        claude_dir.mkdir(parents=True)
        (claude_dir / "statusline.conf").write_text("MAX_COLS=200\n")
        (claude_dir / "account-resets.json").write_text(
            json.dumps(
                {
                    "current@example.com|current-org": {
                        "email": "current@example.com",
                        "org_uuid": "current-org",
                        "five_hour_pct": 90,
                        "five_hour_reset": datetime.fromtimestamp(
                            now + 14400, tz=timezone.utc
                        ).isoformat(),
                        "seven_day_pct": 40,
                        "fable_pct": 53,
                        "last_seen": now - 1800,
                    }
                }
            )
        )
        cache = tmp_path / "cache"
        cache.mkdir()
        usage_cache = cache / "statusline-usage-cache-current.json"
        usage_cache.write_text(
            json.dumps(
                {
                    "five_hour": {
                        "utilization": 85,
                        "resets_at": datetime.fromtimestamp(
                            now - 1800, tz=timezone.utc
                        ).isoformat(),
                    },
                    "seven_day": {"utilization": 37},
                }
            )
        )
        os.utime(usage_cache, (now - 3600, now - 3600))
        cache_clock = tmp_path / "cache-clock"
        cache_clock.touch()
        os.utime(cache_clock, (now - 1200, now - 1200))
        (cache / "statusline-usage-prev-current.json").write_text(
            json.dumps(
                {
                    "ts": now - 7200,
                    "five_hour": 80,
                    "seven_day": 30,
                }
            )
        )
        (cache / "statusline-profile-cache-current.json").write_text(
            json.dumps(
                {
                    "account": {"email": "current@example.com"},
                    "organization": {"uuid": "current-org"},
                }
            )
        )
        profile = tmp_path / "profile"
        profile.mkdir()
        project = tmp_path / "project"
        project.mkdir()
        race_marker = tmp_path / "cache-replaced"
        fake_bin = tmp_path / "bin"
        fake_bin.mkdir()
        fake_cat = fake_bin / "cat"
        fake_cat.write_text(
            """#!/usr/bin/env bash
if [ "$1" = "$RACE_CACHE_FILE" ] && [ ! -e "$RACE_MARKER" ]; then
    /bin/cat "$1"
    : > "$RACE_MARKER"
    /bin/cp "$1" "${RACE_CACHE_FILE}.replacement"
    /bin/mv "${RACE_CACHE_FILE}.replacement" "$RACE_CACHE_FILE"
    touch -r "$RACE_CACHE_CLOCK" "$RACE_CACHE_FILE"
    exit 0
fi
exec /bin/cat "$@"
"""
        )
        fake_cat.chmod(0o755)
        fixture = json.loads((repo / "test/fixtures/input.json").read_text())
        fixture["workspace"]["current_dir"] = str(project)
        script = tmp_path / "statusline.sh"
        script.write_text(
            (repo / "bin/statusline.sh")
            .read_text()
            .replace("/tmp/claude", str(cache))
        )
        env = os.environ.copy()
        env.update(
            {
                "HOME": str(home),
                "TZ": "UTC",
                "CLAUDE_CONFIG_DIR": str(profile),
                "ACCOUNTS_ROUTED_LABEL": "current",
                "ACCOUNTS_ROUTED_EMAIL": "current@example.com",
                "ACCOUNTS_ROUTED_ORG_UUID": "current-org",
                "PATH": f"{fake_bin}:{env['PATH']}",
                "RACE_CACHE_FILE": str(usage_cache),
                "RACE_CACHE_CLOCK": str(cache_clock),
                "RACE_MARKER": str(race_marker),
            }
        )

        result = subprocess.run(
            ["bash", str(script)],
            input=json.dumps(fixture),
            text=True,
            capture_output=True,
            env=env,
            check=True,
        )
        rendered = re.sub(r"\x1b\[[0-9;]*m", "", result.stdout)
        session = next(line for line in rendered.splitlines() if line.startswith("session"))

        assert race_marker.exists()
        assert re.search(r"session\s+.*\s90%(?:\s|$)", session)
        assert "100%" not in session
        assert "85%" not in session

    def test_excluded_account_is_not_rendered(self, tmp_path):
        repo = Path(__file__).resolve().parent.parent
        home = tmp_path / "home"
        claude_dir = home / ".claude"
        claude_dir.mkdir(parents=True)
        (claude_dir / "statusline.conf").write_text(
            'SHOW_ACCOUNT_RESETS=1\n'
            'MAX_COLS=200\n'
            'ACCOUNT_LABELS="acme-max:jane.doe@acme.ai|acme-org '
            'alumni:*@alumni.example.edu"\n'
            'ACCOUNTS_EXCLUDE="alumni"\n'
        )
        resets = {
            "jane.doe@acme.ai|acme-org": {
                "email": "jane.doe@acme.ai",
                "org_uuid": "acme-org",
                "five_hour_pct": 18,
                "seven_day_pct": 20,
                "fable_pct": 24,
                "last_seen": time.time(),
            },
            "jane@alumni.example.edu|alumni-org": {
                "email": "jane@alumni.example.edu",
                "org_uuid": "alumni-org",
                "five_hour_pct": 0,
                "seven_day_pct": 0,
                "fable_pct": 0,
                "last_seen": time.time(),
            },
        }
        (claude_dir / "account-resets.json").write_text(json.dumps(resets))
        project = tmp_path / "project"
        project.mkdir()
        fixture = json.loads((repo / "test/fixtures/input.json").read_text())
        fixture["workspace"]["current_dir"] = str(project)
        script = tmp_path / "statusline.sh"
        script.write_text(
            (repo / "bin/statusline.sh")
            .read_text()
            .replace("/tmp/claude", str(tmp_path / "cache"))
        )
        env = os.environ.copy()
        env.update(
            {
                "HOME": str(home),
                "TZ": "UTC",
                "ACCOUNTS_ROUTED_LABEL": "acme-max",
                "ACCOUNTS_ROUTED_EMAIL": "jane.doe@acme.ai",
                "ACCOUNTS_ROUTED_ORG_UUID": "acme-org",
            }
        )
        # Hermetic: a real session exports its own profile dir, which would
        # replace the fixture launch identity and blank the board.
        env.pop("CLAUDE_CONFIG_DIR", None)

        result = subprocess.run(
            ["bash", str(script)],
            input=json.dumps(fixture),
            text=True,
            capture_output=True,
            env=env,
            check=True,
        )
        rendered = re.sub(r"\x1b\[[0-9;]*m", "", result.stdout)

        assert "Acme-max" in rendered
        assert "alumni" not in rendered
        assert (tmp_path / "cache/statusline-usage-cache.json").is_symlink()
        assert (tmp_path / "cache/statusline-profile-cache.json").is_symlink()

    @pytest.mark.parametrize("credential_source", ["file", "keychain"])
    def test_in_profile_login_replaces_launch_identity_before_ledger_write(
        self,
        tmp_path,
        credential_source,
    ):
        repo = Path(__file__).resolve().parent.parent
        home = tmp_path / "home"
        claude_dir = home / ".claude"
        claude_dir.mkdir(parents=True)
        (claude_dir / "statusline.conf").write_text(
            'MAX_COLS=200\n'
            'ACCOUNT_LABELS="old:old@example.com|old-org new:new@example.com|new-org"\n'
        )
        profile = tmp_path / "profile"
        profile.mkdir()
        credential_blob = json.dumps(
            {"claudeAiOauth": {"accessToken": "new-token"}}
        )
        if credential_source == "file":
            (profile / ".credentials.json").write_text(credential_blob)
        fake_bin = tmp_path / "bin"
        fake_bin.mkdir()
        if credential_source == "keychain":
            fake_security = fake_bin / "security"
            fake_security.write_text(
                "#!/usr/bin/env bash\nprintf '%s' '" + credential_blob + "'\n"
            )
            fake_security.chmod(0o755)
        fake_curl = fake_bin / "curl"
        fake_curl.write_text(
            "#!/usr/bin/env bash\n"
            "case \"$*\" in\n"
            "  *oauth/profile*) printf '%s' "
            "'{\"account\":{\"email\":\"new@example.com\"},"
            "\"organization\":{\"uuid\":\"new-org\"}}' ;;\n"
            "  *oauth/usage*) printf '%s' "
            "'{\"five_hour\":{\"utilization\":1},\"seven_day\":{\"utilization\":2}}' ;;\n"
            "esac\n"
        )
        fake_curl.chmod(0o755)
        project = tmp_path / "project"
        project.mkdir()
        fixture = json.loads((repo / "test/fixtures/input.json").read_text())
        fixture["workspace"]["current_dir"] = str(project)
        script = tmp_path / "statusline.sh"
        script.write_text(
            (repo / "bin/statusline.sh")
            .read_text()
            .replace("/tmp/claude", str(tmp_path / "cache"))
        )
        env = os.environ.copy()
        env.update(
            {
                "HOME": str(home),
                "PATH": f"{fake_bin}:{env['PATH']}",
                "TZ": "UTC",
                "CLAUDE_CONFIG_DIR": str(profile),
                "ACCOUNTS_ROUTED_LABEL": "old",
                "ACCOUNTS_ROUTED_EMAIL": "old@example.com",
                "ACCOUNTS_ROUTED_ORG_UUID": "old-org",
            }
        )

        result = subprocess.run(
            ["bash", str(script)],
            input=json.dumps(fixture),
            text=True,
            capture_output=True,
            env=env,
            check=True,
        )
        rendered = re.sub(r"\x1b\[[0-9;]*m", "", result.stdout)
        ledger = json.loads((claude_dir / "daily-cost.json").read_text())
        session = ledger["sessions"][fixture["session_id"]]

        assert "new@example.com" in rendered
        assert "old@example.com" not in rendered
        assert session["acct"] == "new"

    def test_failed_first_profile_fetch_does_not_use_launch_identity(self, tmp_path):
        repo = Path(__file__).resolve().parent.parent
        home = tmp_path / "home"
        claude_dir = home / ".claude"
        claude_dir.mkdir(parents=True)
        (claude_dir / "statusline.conf").write_text(
            'MAX_COLS=200\nACCOUNT_LABELS="old:old@example.com|old-org"\n'
        )
        profile = tmp_path / "profile"
        profile.mkdir()
        (profile / ".credentials.json").write_text(
            json.dumps({"claudeAiOauth": {"accessToken": "new-token"}})
        )
        fake_bin = tmp_path / "bin"
        fake_bin.mkdir()
        fake_curl = fake_bin / "curl"
        fake_curl.write_text("#!/usr/bin/env bash\nexit 1\n")
        fake_curl.chmod(0o755)
        project = tmp_path / "project"
        project.mkdir()
        fixture = json.loads((repo / "test/fixtures/input.json").read_text())
        fixture["workspace"]["current_dir"] = str(project)
        script = tmp_path / "statusline.sh"
        script.write_text(
            (repo / "bin/statusline.sh")
            .read_text()
            .replace("/tmp/claude", str(tmp_path / "cache"))
        )
        env = os.environ.copy()
        env.update(
            {
                "HOME": str(home),
                "PATH": f"{fake_bin}:{env['PATH']}",
                "TZ": "UTC",
                "CLAUDE_CONFIG_DIR": str(profile),
                "ACCOUNTS_ROUTED_LABEL": "old",
                "ACCOUNTS_ROUTED_EMAIL": "old@example.com",
                "ACCOUNTS_ROUTED_ORG_UUID": "old-org",
            }
        )

        result = subprocess.run(
            ["bash", str(script)],
            input=json.dumps(fixture),
            text=True,
            capture_output=True,
            env=env,
            check=True,
        )
        rendered = re.sub(r"\x1b\[[0-9;]*m", "", result.stdout)
        ledger = json.loads((claude_dir / "daily-cost.json").read_text())
        session = ledger["sessions"][fixture["session_id"]]

        assert "old@example.com" not in rendered
        assert "acct" not in session

    def test_best_next_marker_matches_route_mode_and_quarantine(
        self,
        tmp_path,
    ):
        repo = Path(__file__).resolve().parent.parent
        home = tmp_path / "home"
        claude_dir = home / ".claude"
        accounts_dir = home / ".accounts"
        claude_dir.mkdir(parents=True)
        accounts_dir.mkdir()
        (claude_dir / "statusline.conf").write_text(
            'SHOW_ACCOUNT_RESETS=1\n'
            'MAX_COLS=200\n'
            'ACCOUNT_LABELS="current:current@example.com|cur-org '
            'walled:walled@example.com|walled-org '
            'quarantined:quarantined@example.com|quarantined-org '
            'fresh:fresh@example.com|fresh-org"\n'
        )
        resets = {
            "current@example.com|cur-org": {
                "email": "current@example.com",
                "org_uuid": "cur-org",
                "five_hour_pct": 75,
                "seven_day_pct": 30,
                "last_seen": time.time(),
            },
            # Fresh 5h window but weekly-walled — the router would never pick it.
            "walled@example.com|walled-org": {
                "email": "walled@example.com",
                "org_uuid": "walled-org",
                "five_hour_pct": 5,
                "seven_day_pct": 97,
                "last_seen": time.time(),
            },
            "quarantined@example.com|quarantined-org": {
                "email": "quarantined@example.com",
                "org_uuid": "quarantined-org",
                "five_hour_pct": 5,
                "seven_day_pct": 5,
                "last_seen": time.time(),
            },
            "fresh@example.com|fresh-org": {
                "email": "fresh@example.com",
                "org_uuid": "fresh-org",
                "five_hour_pct": 20,
                "seven_day_pct": 20,
                "last_seen": time.time(),
            },
        }
        (claude_dir / "account-resets.json").write_text(json.dumps(resets))
        (accounts_dir / "session-limits.json").write_text(
            json.dumps(
                {
                    "quarantined@example.com|quarantined-org": {
                        "expires_at": time.time() + 3600,
                    },
                    "fresh@example.com|fresh-org": {
                        "expires_at": time.time() - 1,
                    },
                }
            )
        )
        profile_payload = json.dumps(
            {"account": {"email": "current@example.com"}, "organization": {"uuid": "cur-org"}}
        )
        usage_payload = json.dumps(
            {"five_hour": {"utilization": 75}, "seven_day": {"utilization": 30}}
        )
        # Pre-seeded fresh caches + matching token hash: no refresh, no network —
        # the render reads exactly this identity/usage (marker needs current 5h ≥ 70).
        token = "statusline-test-token"
        cache = tmp_path / "cache"
        cache.mkdir()
        (cache / "statusline-token-hash-current").write_text(
            hashlib.sha256(token.encode()).hexdigest()[:16] + "\n"
        )
        (cache / "statusline-profile-cache-current.json").write_text(profile_payload)
        (cache / "statusline-usage-cache-current.json").write_text(usage_payload)
        fake_bin = tmp_path / "bin"
        fake_bin.mkdir()
        fake_curl = fake_bin / "curl"
        fake_curl.write_text(
            "#!/usr/bin/env bash\n"
            'case "$*" in\n'
            f"  *oauth/profile*) printf '%s' '{profile_payload}' ;;\n"
            f"  *oauth/usage*) printf '%s' '{usage_payload}' ;;\n"
            "esac\n"
        )
        fake_curl.chmod(0o755)
        project = tmp_path / "project"
        project.mkdir()
        fixture = json.loads((repo / "test/fixtures/input.json").read_text())
        fixture["workspace"]["current_dir"] = str(project)
        script = tmp_path / "statusline.sh"
        script.write_text(
            (repo / "bin/statusline.sh")
            .read_text()
            .replace("/tmp/claude", str(cache))
        )
        env = os.environ.copy()
        env.update(
            {
                "HOME": str(home),
                "PATH": f"{fake_bin}:{env['PATH']}",
                "TZ": "UTC",
                "CLAUDE_CODE_OAUTH_TOKEN": token,
                "ACCOUNTS_ROUTED_LABEL": "current",
                "ACCOUNTS_ROUTED_EMAIL": "current@example.com",
                "ACCOUNTS_ROUTED_ORG_UUID": "cur-org",
            }
        )
        # Hermetic: a real session exports its own profile dir, which would
        # replace the fixture launch identity and blank the board.
        env.pop("CLAUDE_CONFIG_DIR", None)

        def render():
            result = subprocess.run(
                ["bash", str(script)],
                input=json.dumps(fixture),
                text=True,
                capture_output=True,
                env=env,
                check=True,
            )
            return re.sub(r"\x1b\[[0-9;]*m", "", result.stdout)

        rendered = render()
        marked = [line for line in rendered.splitlines() if "✓ best next" in line]
        quarantined = next(
            line for line in rendered.splitlines() if "Quarantined" in line
        )

        assert marked, rendered
        assert all("Fresh" in line for line in marked), rendered
        assert not any("Walled" in line for line in marked), rendered
        assert not any("Quarantined" in line for line in marked), rendered
        assert "100%" in quarantined

        resets["walled@example.com|walled-org"]["seven_day_pct"] = 85
        (claude_dir / "account-resets.json").write_text(
            json.dumps(
                {
                    key: value
                    for key, value in resets.items()
                    if key
                    in {
                        "current@example.com|cur-org",
                        "walled@example.com|walled-org",
                    }
                }
            )
        )
        (accounts_dir / "session-limits.json").write_text("{}")

        rendered = render()
        assert "✓ best next" not in rendered, rendered

        resets["walled@example.com|walled-org"].pop("seven_day_pct")
        (claude_dir / "account-resets.json").write_text(
            json.dumps(
                {
                    "current@example.com|cur-org": resets[
                        "current@example.com|cur-org"
                    ],
                    "walled@example.com|walled-org": resets[
                        "walled@example.com|walled-org"
                    ],
                }
            )
        )

        rendered = render()
        assert "✓ best next" not in rendered, rendered

        (claude_dir / "account-resets.json").write_text(
            json.dumps(
                {
                    "current@example.com|cur-org": resets[
                        "current@example.com|cur-org"
                    ],
                    "walled@example.com|walled-org": {
                        "email": "walled@example.com",
                        "org_uuid": "walled-org",
                        "five_hour_pct": 79.6,
                        "seven_day_pct": 79.6,
                        "last_seen": time.time(),
                    },
                }
            )
        )
        rendered = render()
        marked = [line for line in rendered.splitlines() if "✓ best next" in line]
        assert marked and all("Walled" in line for line in marked), rendered

        (accounts_dir / "mode.json").write_text('{"mode":"fable"}')
        (claude_dir / "account-resets.json").write_text(
            json.dumps(
                {
                    "current@example.com|cur-org": resets[
                        "current@example.com|cur-org"
                    ],
                    "fresh@example.com|fresh-org": {
                        "email": "fresh@example.com",
                        "org_uuid": "fresh-org",
                        "five_hour_pct": 100,
                        "seven_day_pct": 100,
                        "fable_pct": 99,
                        "last_seen": time.time(),
                    },
                }
            )
        )
        rendered = render()
        marked = [line for line in rendered.splitlines() if "✓ best next" in line]
        assert marked and all("Fresh" in line for line in marked), rendered

        resets["fresh@example.com|fresh-org"]["fable_pct"] = 100
        (claude_dir / "account-resets.json").write_text(json.dumps(resets))
        rendered = render()
        assert "✓ best next" not in rendered, rendered

        (claude_dir / "account-resets.json").write_text(
            json.dumps(
                {
                    "current@example.com|cur-org": resets[
                        "current@example.com|cur-org"
                    ],
                    "walled@example.com|walled-org": {
                        "email": "walled@example.com",
                        "org_uuid": "walled-org",
                        "five_hour_pct": 5,
                        "seven_day_pct": 5,
                        "fable_pct": 50,
                        "last_seen": time.time(),
                    },
                    "fresh@example.com|fresh-org": {
                        "email": "fresh@example.com",
                        "org_uuid": "fresh-org",
                        "five_hour_pct": 70,
                        "seven_day_pct": 70,
                        "fable_pct": 10,
                        "last_seen": time.time(),
                    },
                }
            )
        )
        rendered = render()
        marked = [line for line in rendered.splitlines() if "✓ best next" in line]
        assert marked and all("Fresh" in line for line in marked), rendered

        (claude_dir / "statusline.conf").write_text(
            'SHOW_ACCOUNT_RESETS=1\n'
            'MAX_COLS=200\n'
            'ACCOUNT_LABELS="current:current@example.com|cur-org '
            'zulu:a@example.com|a-org alpha:z@example.com|z-org"\n'
        )
        (accounts_dir / "mode.json").unlink()
        (claude_dir / "account-resets.json").write_text(
            json.dumps(
                {
                    "current@example.com|cur-org": resets[
                        "current@example.com|cur-org"
                    ],
                    "a@example.com|a-org": {
                        "email": "a@example.com",
                        "org_uuid": "a-org",
                        "five_hour_pct": 10,
                        "seven_day_pct": 20,
                        "last_seen": time.time(),
                    },
                    "z@example.com|z-org": {
                        "email": "z@example.com",
                        "org_uuid": "z-org",
                        "five_hour_pct": 10,
                        "seven_day_pct": 20,
                        "last_seen": time.time(),
                    },
                }
            )
        )

        rendered = render()
        marked = [line for line in rendered.splitlines() if "✓ best next" in line]
        assert marked and all("Alpha" in line for line in marked), rendered

        set_mode_config = (
            'SHOW_ACCOUNT_RESETS=1\n'
            'MAX_COLS=200\n'
            'ACCOUNT_LABELS="current:current@example.com|cur-org '
            'target:target@example.com|target-org '
            'safe:safe@example.com|safe-org"\n'
        )
        (claude_dir / "statusline.conf").write_text(
            set_mode_config + 'ACCOUNTS_EXCLUDE="target"\n'
        )
        (accounts_dir / "mode.json").write_text('{"mode":"set","label":"target"}')
        (claude_dir / "account-resets.json").write_text(
            json.dumps(
                {
                    "current@example.com|cur-org": resets[
                        "current@example.com|cur-org"
                    ],
                    "target@example.com|target-org": {
                        "email": "target@example.com",
                        "org_uuid": "target-org",
                        "five_hour_pct": 100,
                        "seven_day_pct": 100,
                        "last_seen": time.time(),
                    },
                    "safe@example.com|safe-org": {
                        "email": "safe@example.com",
                        "org_uuid": "safe-org",
                        "five_hour_pct": 10,
                        "seven_day_pct": 10,
                        "last_seen": time.time(),
                    },
                }
            )
        )
        target_blob = {
            "email": "target@example.com",
            "org_uuid": "target-org",
            "blob": json.dumps(
                {
                    "claudeAiOauth": {
                        "refreshToken": "rt",
                        "refreshTokenExpiresAt": int((time.time() + 3600) * 1000),
                    }
                }
            ),
        }
        (accounts_dir / "blobs.json").write_text(
            json.dumps({"accounts": {"target": target_blob}})
        )

        rendered = render()
        marked = [line for line in rendered.splitlines() if "✓ best next" in line]
        assert marked and all("Target" in line for line in marked), rendered
        assert not any("Safe" in line for line in marked), rendered

        (accounts_dir / "mode.json").write_text('{"mode":"set","label":"current"}')
        rendered = render()
        assert "✓ best next" not in rendered, rendered

        (claude_dir / "statusline.conf").write_text(set_mode_config)
        (accounts_dir / "mode.json").write_text('{"mode":"set","label":"target"}')
        target_blob["auth_dead_at"] = int(time.time())
        (accounts_dir / "blobs.json").write_text(
            json.dumps({"accounts": {"target": target_blob}})
        )

        rendered = render()
        assert "✓ best next" not in rendered, rendered
        assert "Target" in rendered and "needs reauth" in rendered, rendered

        del target_blob["auth_dead_at"]
        target_blob["blob"] = json.dumps(
            {
                "claudeAiOauth": {
                    "refreshToken": "rt",
                    "refreshTokenExpiresAt": int((time.time() - 60) * 1000),
                }
            }
        )
        (accounts_dir / "blobs.json").write_text(
            json.dumps({"accounts": {"target": target_blob}})
        )

        rendered = render()
        assert "✓ best next" not in rendered, rendered
        assert "Target" in rendered and "needs reauth" in rendered, rendered


# ---- Verified auth state (auth_dead_at) ----


def _blob(access_exp_ms: int | None = None, refresh: str | None = "rt") -> str:
    oauth: dict = {"accessToken": "at"}
    if access_exp_ms is not None:
        oauth["expiresAt"] = access_exp_ms
    if refresh is not None:
        oauth["refreshToken"] = refresh
    return json.dumps({"claudeAiOauth": oauth})


NOW_TS = 1_800_000_000.0
LIVE_MS = int((NOW_TS + 3600) * 1000)
PAST_MS = int((NOW_TS - 3600) * 1000)


class TestEntryNeedsLogin:
    def test_alive_blob_no_flag(self):
        assert accounts.entry_needs_login({"blob": _blob(LIVE_MS)}, NOW_TS) is False

    def test_auth_dead_flag_wins_over_alive_metadata(self):
        entry = {"blob": _blob(LIVE_MS), "auth_dead_at": int(NOW_TS) - 5}
        assert accounts.entry_needs_login(entry, NOW_TS) is True

    def test_metadata_dead_blob(self):
        assert accounts.entry_needs_login({"blob": _blob(LIVE_MS, refresh=None)}, NOW_TS) is True

    def test_set_entry_blob_clears_flag(self):
        entry = {"blob": _blob(PAST_MS), "auth_dead_at": 123}
        accounts.set_entry_blob(entry, _blob(LIVE_MS))
        assert "auth_dead_at" not in entry
        assert accounts.entry_needs_login(entry, NOW_TS) is False


class TestVerifyEntryAuth:
    @pytest.fixture(autouse=True)
    def _no_keychain(self, monkeypatch):
        # Hermetic: never read the real keychain; item-backed behavior has
        # its own tests below.
        monkeypatch.setattr(accounts, "kc_read", lambda *a, **k: None)

    def test_live_access_token_short_circuits(self, monkeypatch):
        def boom(_blob):
            raise AssertionError("refresh must not run for a live access token")

        monkeypatch.setattr(accounts, "refresh_blob_access", boom)
        entry = {"blob": _blob(LIVE_MS)}
        assert accounts.verify_entry_auth("gmail", entry, NOW_TS) == "ok"

    def test_rejected_refresh_marks_dead(self, monkeypatch):

        def rejected(_blob):
            raise accounts.TokenRefreshError("401")

        monkeypatch.setattr(accounts, "refresh_blob_access", rejected)
        entry = {"blob": _blob(PAST_MS)}
        assert accounts.verify_entry_auth("gmail", entry, NOW_TS) == "dead"
        assert entry["auth_dead_at"] == int(NOW_TS)

    def test_throttle_is_unavailable_not_dead(self, monkeypatch):
        def throttled(_blob):
            raise accounts.TokenRefreshError("429")

        monkeypatch.setattr(accounts, "refresh_blob_access", throttled)
        entry = {"blob": _blob(PAST_MS)}
        assert accounts.verify_entry_auth("gmail", entry, NOW_TS) == "unavailable"
        assert "auth_dead_at" not in entry

    def test_no_usable_refresh_token_marks_dead(self, monkeypatch):
        monkeypatch.setattr(accounts, "refresh_blob_access", lambda _b: None)
        entry = {"blob": _blob(PAST_MS)}
        assert accounts.verify_entry_auth("gmail", entry, NOW_TS) == "dead"

    def test_successful_rotation_persists_and_clears(self, monkeypatch):
        written: list[tuple[str, str]] = []
        rotated = _blob(LIVE_MS)
        monkeypatch.setattr(accounts, "refresh_blob_access", lambda _b: rotated)
        monkeypatch.setattr(
            accounts, "write_profile_credentials", lambda label, blob: written.append((label, blob))
        )
        entry = {"blob": _blob(PAST_MS), "auth_dead_at": 123}
        assert accounts.verify_entry_auth("gmail", entry, NOW_TS) == "ok_rotated"
        assert entry["blob"] == rotated
        assert "auth_dead_at" not in entry
        assert written == [("gmail", rotated)]


class TestAuthDeadRouting:
    def test_route_rows_marks_flagged_entry_expired_and_pick_skips(self, monkeypatch):
        monkeypatch.setattr(
            accounts,
            "load_resets",
            lambda: {
                "a@x|1": {"last_seen": NOW_TS},
                "b@x|2": {"last_seen": NOW_TS},
            },
        )
        blobs = {
            "accounts": {
                "dead": {
                    "blob": _blob(LIVE_MS),
                    "email": "a@x",
                    "org_uuid": "1",
                    "auth_dead_at": 5,
                },
                "alive": {"blob": _blob(LIVE_MS), "email": "b@x", "org_uuid": "2"},
            }
        }
        rows = accounts.route_rows(blobs, None, NOW_TS)
        by_label = {r["label"]: r for r in rows}
        assert by_label["dead"]["expired"] is True
        assert by_label["alive"]["expired"] is False
        for row in rows:
            row["five_hour"], row["seven_day"] = 10.0, 10.0
        assert accounts.pick_profile_route(rows, set(), None) == "alive"


class TestAnyAuthenticatedProfile:
    def _blobs(self):
        return {
            "accounts": {
                "first": {"email": "first@x", "org_uuid": "1"},
                "second": {"email": "second@x", "org_uuid": "2"},
            }
        }

    def _patch(self, monkeypatch, tmp_path, auth_by_label):
        monkeypatch.setattr(accounts, "load_blobs", self._blobs)
        monkeypatch.setattr(
            accounts,
            "route_rows",
            lambda *_args: [
                accounts_row("first", 100.0, seven_day=100.0),
                accounts_row("second", 100.0, seven_day=100.0),
            ],
        )
        monkeypatch.setattr(accounts, "excluded_labels", set)
        monkeypatch.setattr(
            accounts,
            "verify_entry_auth",
            lambda label, _entry, _now: auth_by_label[label],
        )
        monkeypatch.setattr(
            accounts,
            "ensure_native_profile",
            lambda label, _entry: tmp_path / label,
        )

    def test_skips_a_label_whose_credential_is_not_ok(self, monkeypatch, tmp_path):
        self._patch(monkeypatch, tmp_path, {"first": "expired", "second": "ok"})

        picked = accounts.any_authenticated_profile()

        assert picked["label"] == "second"
        assert picked["profile"] == str(tmp_path / "second")
        assert picked["email"] == "second@x"
        assert picked["org_uuid"] == "2"

    def test_returns_none_when_no_credential_works(self, monkeypatch, tmp_path):
        self._patch(monkeypatch, tmp_path, {"first": "expired", "second": "dead"})

        assert accounts.any_authenticated_profile() is None

    def test_avoid_labels_skip_an_otherwise_good_account(self, monkeypatch, tmp_path):
        self._patch(monkeypatch, tmp_path, {"first": "ok", "second": "ok_rotated"})

        picked = accounts.any_authenticated_profile(avoid_labels={"first"})

        assert picked["label"] == "second"


class TestCaptureLiveClearsFlag:
    def test_matching_live_token_clears_auth_dead(self, monkeypatch, tmp_path):
        live = _blob(LIVE_MS)
        monkeypatch.setattr(accounts, "live_cred", lambda: (live, "keychain"))
        saved: list[dict] = []
        monkeypatch.setattr(accounts, "save_blobs", saved.append)
        blobs = {"accounts": {"acme-max": {"blob": live, "auth_dead_at": 99}}}
        assert accounts.capture_live_to_blobs(blobs) == "acme-max"
        assert "auth_dead_at" not in blobs["accounts"]["acme-max"]
        assert saved, "clear must persist"

    def test_matching_live_token_without_flag_saves_nothing(self, monkeypatch):
        live = _blob(LIVE_MS)
        monkeypatch.setattr(accounts, "live_cred", lambda: (live, "keychain"))
        monkeypatch.setattr(
            accounts, "save_blobs", lambda _b: (_ for _ in ()).throw(AssertionError("no write"))
        )
        blobs = {"accounts": {"acme-max": {"blob": live}}}
        assert accounts.capture_live_to_blobs(blobs) == "acme-max"


class TestProfileKeychain:
    def test_service_name_is_sha256_prefix_of_config_dir(self):
        import hashlib as _h

        svc = accounts.profile_keychain_service("gmail")
        digest = _h.sha256(str(accounts.native_profile_path("gmail")).encode()).hexdigest()[:8]
        assert svc == f"Claude Code-credentials-{digest}"

    def test_live_blob_prefers_item_over_file(self, monkeypatch):
        monkeypatch.setattr(accounts, "kc_read", lambda _svc: "ITEM")
        assert accounts.profile_live_blob("gmail") == "ITEM"

    def test_live_blob_falls_back_to_file_then_none(self, monkeypatch, tmp_path):
        monkeypatch.setattr(accounts, "kc_read", lambda _svc: None)
        monkeypatch.setattr(accounts, "PROFILES_PATH", tmp_path)
        assert accounts.profile_live_blob("gmail") is None
        prof = tmp_path / "gmail"
        prof.mkdir()
        (prof / ".credentials.json").write_text("FILE")
        assert accounts.profile_live_blob("gmail") == "FILE"

    def test_item_backed_profile_routes_without_refresh(self, monkeypatch):
        monkeypatch.setattr(accounts, "kc_read", lambda _svc: _blob(LIVE_MS))

        def boom(_blob):
            raise AssertionError("must not exercise cc-owned lineage")

        monkeypatch.setattr(accounts, "refresh_blob_access", boom)
        entry = {"blob": _blob(PAST_MS)}
        assert accounts.verify_entry_auth("gmail", entry, NOW_TS) == "ok"

    def test_metadata_dead_item_marks_needs_login(self, monkeypatch):
        # An item whose refresh expiry lapsed: cc keeps choosing it by
        # existence, so this is a true needs-/login, not a routable row.
        dead_item = json.dumps(
            {
                "claudeAiOauth": {
                    "accessToken": "at",
                    "refreshToken": "rt",
                    "refreshTokenExpiresAt": int((NOW_TS - 60) * 1000),
                }
            }
        )
        monkeypatch.setattr(accounts, "kc_read", lambda _svc: dead_item)
        entry = {"blob": _blob(PAST_MS)}
        assert accounts.verify_entry_auth("gmail", entry, NOW_TS) == "dead"
        assert entry["auth_dead_at"] == int(NOW_TS)


class TestSyncReadsLiveLineage:
    def test_imports_rotation_from_item_and_clears_flag(self, monkeypatch):
        fresh = _blob(LIVE_MS)
        monkeypatch.setattr(accounts, "profile_live_blob", lambda _l: fresh)
        monkeypatch.setattr(accounts, "fetch_profile", lambda _t: {"ident": 1})
        monkeypatch.setattr(
            accounts,
            "identity_from_profile",
            lambda _p: {"email": "a@x", "org_uuid": "1", "org_type": "t"},
        )
        blobs = {
            "accounts": {
                "gmail": {
                    "blob": _blob(PAST_MS),
                    "email": "a@x",
                    "org_uuid": "1",
                    "auth_dead_at": 9,
                }
            }
        }
        blocked = accounts.sync_profile_credentials(blobs, persist=False)
        assert blocked == set()
        entry = blobs["accounts"]["gmail"]
        assert entry["blob"] == fresh
        assert "auth_dead_at" not in entry

    def test_expired_candidate_is_stale_not_blocked(self, monkeypatch):
        # sync compares against the real clock, so build a really-expired blob.
        really_past = int((time.time() - 3600) * 1000)
        monkeypatch.setattr(accounts, "profile_live_blob", lambda _l: _blob(really_past))
        monkeypatch.setattr(accounts, "fetch_profile", lambda _t: None)
        blobs = {"accounts": {"gmail": {"blob": _blob(LIVE_MS), "email": "a@x", "org_uuid": "1"}}}
        blocked = accounts.sync_profile_credentials(blobs, persist=False)
        assert blocked == set()
        # stored blob untouched
        assert accounts.blob_access_expiry(blobs["accounts"]["gmail"]["blob"]) is not None


class TestMismatchIsVisible:
    def test_identity_mismatch_repairs_without_false_login_warning(self, monkeypatch):
        fresh = _blob(LIVE_MS)
        monkeypatch.setattr(accounts, "profile_live_blob", lambda _l: fresh)
        monkeypatch.setattr(accounts, "fetch_profile", lambda _t: {"i": 1})
        monkeypatch.setattr(
            accounts,
            "identity_from_profile",
            lambda _p: {"email": "WRONG@x", "org_uuid": "9", "org_type": "t"},
        )
        monkeypatch.setattr(accounts, "_write_0600", lambda _p, _b: None)
        monkeypatch.setattr(accounts, "save_blobs", lambda _b: None)
        blobs = {
            "accounts": {
                "gmail": {"blob": _blob(LIVE_MS, refresh="older"), "email": "a@x", "org_uuid": "1"}
            }
        }
        accounts.sync_profile_credentials(blobs, persist=True)
        assert "auth_dead_at" not in blobs["accounts"]["gmail"]


CONF_TEXT = (
    "# Accounts\n"
    '# ACCOUNT_LABELS="work:*@example.com"\n'
    'ACCOUNT_LABELS="other:o@example.com|o-org work:w@example.com|w-org"  # keep\n'
    "SHOW_ACCOUNT_RESETS=1"
)
WORK_TOKEN = "work:w@example.com|w-org"
REMOTE = 'PATH="$HOME/.accounts/bin:$HOME/.local/bin:$PATH" accounts'


class TestConfLabelEdit:
    def test_replaces_only_the_label_token(self, tmp_path, monkeypatch):
        monkeypatch.setattr(accounts, "CONF_PATH", tmp_path / "statusline.conf")
        accounts.CONF_PATH.write_text(CONF_TEXT)

        accounts.set_conf_label_token("work", "work:new@example.com|n-org")

        assert accounts.CONF_PATH.read_text() == CONF_TEXT.replace(
            "other:o@example.com|o-org work:w@example.com|w-org",
            "other:o@example.com|o-org work:new@example.com|n-org",
        )
        assert accounts.load_label_pairs() == [
            ("other", "o@example.com", "o-org"),
            ("work", "new@example.com", "n-org"),
        ]

    def test_appends_the_line_when_the_conf_has_none(self, tmp_path, monkeypatch):
        monkeypatch.setattr(accounts, "CONF_PATH", tmp_path / "statusline.conf")
        accounts.CONF_PATH.write_text("SHOW_ACCOUNT_RESETS=1")

        accounts.set_conf_label_token("work", WORK_TOKEN)

        assert accounts.CONF_PATH.read_text() == f'SHOW_ACCOUNT_RESETS=1\nACCOUNT_LABELS="{WORK_TOKEN}"\n'


class TestMoveAccount:
    WORK = {"blob": _live_blob("work-token"), "email": "w@example.com", "org_uuid": "w-org"}
    OTHER = {"blob": _live_blob("other-token"), "email": "o@example.com", "org_uuid": "o-org"}

    def _paths(self, tmp_path, monkeypatch, accounts_map):
        for name, leaf in (
            ("LOCK_PATH", "accounts.lock"),
            ("MODE_PATH", "mode.json"),
            ("BLOBS_PATH", "blobs.json"),
            ("CONF_PATH", "statusline.conf"),
            ("PROFILES_PATH", "profiles"),
            ("CLAUDE_HOME", "claude"),
            ("CLAUDE_STATE_PATH", ".claude.json"),
            ("LEASES_PATH", "leases.json"),
            ("MIRROR_LOG", "accounts-mirror.log"),
        ):
            monkeypatch.setattr(accounts, name, tmp_path / leaf)
        monkeypatch.setattr(accounts, "_lock_depth", 0)
        monkeypatch.setattr(accounts, "fetch_profile", lambda _token: None)
        monkeypatch.setattr(accounts, "retire_legacy_route_agent", lambda: None)
        accounts.CLAUDE_HOME.mkdir()
        accounts.CONF_PATH.write_text(CONF_TEXT)
        accounts.save_blobs({"version": 1, "accounts": accounts_map})
        self.keychain: dict[str, str] = {}
        self.deleted: list[str] = []
        self.polls = 0

        def kc_delete(service):
            self.deleted.append(service)
            self.keychain.pop(service, None)
            return True

        def poll():
            self.polls += 1
            return 0

        monkeypatch.setattr(accounts, "kc_read", lambda service, account=None: self.keychain.get(service))
        monkeypatch.setattr(accounts, "kc_delete", kc_delete)
        monkeypatch.setattr(accounts, "poll_and_write_snapshot", poll)

    def _ssh(self, monkeypatch, *results):
        calls: list[dict] = []
        queue = list(results)
        real_run = subprocess.run

        def run(argv, **kwargs):
            if argv[0] != "ssh":
                return real_run(argv, **kwargs)
            calls.append({"argv": argv, "input": kwargs.get("input")})
            return queue.pop(0)

        monkeypatch.setattr(accounts.subprocess, "run", run)
        return calls

    @staticmethod
    def _done(returncode=0, stdout="", stderr=""):
        return subprocess.CompletedProcess([], returncode, stdout, stderr)

    @staticmethod
    def _stored():
        return accounts.load_blobs()["accounts"]

    def _payload(self, entry=None):
        return {"label": "work", "entry": entry or self.WORK, "label_line": WORK_TOKEN}

    @pytest.mark.parametrize("command", ["export", "import"])
    def test_export_and_import_refuse_outside_a_move(self, tmp_path, monkeypatch, capsys, command):
        self._paths(tmp_path, monkeypatch, {"other": self.OTHER})
        monkeypatch.delenv("ACCOUNTS_MOVE", raising=False)
        monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(self._payload())))

        with pytest.raises(SystemExit):
            accounts.main([command, "work"] if command == "export" else [command])

        captured = capsys.readouterr()
        assert captured.out == ""
        assert "accounts login --box HOST LABEL" in captured.err
        assert self._stored() == {"other": self.OTHER}

    def test_export_refuses_a_terminal(self, tmp_path, monkeypatch, capsys):
        self._paths(tmp_path, monkeypatch, {"work": self.WORK})
        monkeypatch.setenv("ACCOUNTS_MOVE", "1")
        monkeypatch.setattr(sys.stdout, "isatty", lambda: True)

        with pytest.raises(SystemExit):
            accounts.cmd_export(types.SimpleNamespace(label="work"))

        assert capsys.readouterr().out == ""

    def test_export_ships_the_profile_login_and_a_label_line_from_its_identity(
        self, tmp_path, monkeypatch, capsys
    ):
        self._paths(tmp_path, monkeypatch, {"work": self.WORK})
        monkeypatch.setenv("ACCOUNTS_MOVE", "1")
        accounts.CONF_PATH.write_text('ACCOUNT_LABELS="work:stale@example.com|stale-org"\n')
        rotated = _live_blob("rotated-token")
        accounts.ensure_native_profile("work", {"blob": rotated})
        monkeypatch.setattr(
            accounts,
            "fetch_profile",
            lambda _token: {"account": {"email": "w@example.com"}, "organization": {"uuid": "w-org"}},
        )

        accounts.cmd_export(types.SimpleNamespace(label="work"))

        payload = json.loads(capsys.readouterr().out)
        assert payload["label"] == "work"
        assert payload["entry"]["blob"] == rotated
        assert payload["label_line"] == WORK_TOKEN

    def test_import_installs_the_account_over_an_earlier_tenancy(self, tmp_path, monkeypatch, capsys):
        self._paths(tmp_path, monkeypatch, {"other": self.OTHER})
        accounts.CONF_PATH.write_text(CONF_TEXT.replace(f" {WORK_TOKEN}", ""))
        profile = accounts.ensure_native_profile("work", {"blob": _live_blob("earlier-token")})
        (profile / ".claude.json").write_text(json.dumps({"oauthAccount": {"emailAddress": "old@example.com"}}))
        self.keychain[accounts.profile_keychain_service("work")] = _live_blob("earlier-token")
        monkeypatch.setenv("ACCOUNTS_MOVE", "1")
        monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(self._payload())))

        accounts.cmd_import(types.SimpleNamespace())

        assert capsys.readouterr().out == "imported work\n"
        assert self._stored()["work"] == self.WORK
        assert ("work", "w@example.com", "w-org") in accounts.load_label_pairs()
        assert self.deleted == [accounts.profile_keychain_service("work")]
        assert (profile / ".credentials.json").read_text() == self.WORK["blob"]
        assert "oauthAccount" not in json.loads((profile / ".claude.json").read_text())
        assert self.polls == 1

    @pytest.mark.parametrize(
        "stored",
        [
            {"other": {"blob": "b", "email": "w@example.com", "org_uuid": "w-org"}},
            {"work": {"blob": "b", "email": "someone@example.com", "org_uuid": "s-org"}},
        ],
        ids=["identity-under-another-label", "label-holds-another-identity"],
    )
    def test_import_refuses_an_identity_collision(self, tmp_path, monkeypatch, stored):
        self._paths(tmp_path, monkeypatch, stored)

        with pytest.raises(accounts.AccountsError):
            accounts.import_account(self._payload())

        assert self._stored() == stored
        assert accounts.CONF_PATH.read_text() == CONF_TEXT

    def test_import_replaces_the_login_of_the_same_account(self, tmp_path, monkeypatch):
        self._paths(tmp_path, monkeypatch, {"work": self.WORK})
        fresh = {**self.WORK, "blob": _live_blob("fresh-token")}

        accounts.import_account(self._payload(fresh))

        assert self._stored()["work"] == fresh

    def _resolves_to_work(self, monkeypatch):
        monkeypatch.setattr(
            accounts,
            "fetch_profile",
            lambda _token: {
                "account": {"email": "w@example.com"},
                "organization": {"uuid": "w-org", "organization_type": "team", "plan_display_name": "Max"},
            },
        )

    def test_register_records_the_profile_login_as_the_account_it_resolves_to(
        self, tmp_path, monkeypatch, capsys
    ):
        self._paths(tmp_path, monkeypatch, {"other": self.OTHER})
        accounts.CONF_PATH.write_text(CONF_TEXT.replace(f" {WORK_TOKEN}", ""))
        self._resolves_to_work(monkeypatch)
        login = _live_blob("box-login-token")
        profile = accounts.prepare_login_profile("work")
        (profile / ".credentials.json").write_text(login)

        accounts.main(["register", "work"])

        assert capsys.readouterr().out == "registered work: w@example.com\n"
        assert self._stored()["work"] == {
            "blob": login,
            "email": "w@example.com",
            "org_uuid": "w-org",
            "org_type": "team",
            "plan": "Max",
        }
        assert ("work", "w@example.com", "w-org") in accounts.load_label_pairs()
        assert self.polls == 1

    def test_register_leaves_a_keychain_held_login_in_place(self, tmp_path, monkeypatch):
        self._paths(tmp_path, monkeypatch, {})
        self._resolves_to_work(monkeypatch)
        login = _live_blob("keychain-login-token")
        service = accounts.profile_keychain_service("work")
        self.keychain[service] = login

        accounts.register_account("work")

        assert self._stored()["work"]["blob"] == login
        assert self.keychain[service] == login

    def test_register_refuses_an_account_another_label_holds(self, tmp_path, monkeypatch):
        stored = {"other": {"blob": "b", "email": "w@example.com", "org_uuid": "w-org"}}
        self._paths(tmp_path, monkeypatch, stored)
        self._resolves_to_work(monkeypatch)
        self.keychain[accounts.profile_keychain_service("work")] = _live_blob("box-login-token")

        with pytest.raises(accounts.AccountsError, match="'other' already holds this account"):
            accounts.register_account("work")

        assert self._stored() == stored
        assert accounts.CONF_PATH.read_text() == CONF_TEXT

    @pytest.mark.parametrize(
        ("login", "refusal"),
        [(None, "has no login"), (_live_blob("box-login-token"), "did not resolve to an account")],
        ids=["no-login", "unresolved-login"],
    )
    def test_register_refuses_a_profile_without_a_resolvable_login(
        self, tmp_path, monkeypatch, login, refusal
    ):
        self._paths(tmp_path, monkeypatch, {})
        if login:
            self.keychain[accounts.profile_keychain_service("work")] = login

        with pytest.raises(accounts.AccountsError, match=refusal):
            accounts.register_account("work")

        assert self._stored() == {}

    @pytest.mark.parametrize("hold", ["pinned", "never_leaves"])
    def test_forget_keeps_a_label_still_in_use(self, tmp_path, monkeypatch, hold):
        self._paths(tmp_path, monkeypatch, {"work": self.WORK})
        monkeypatch.setattr(accounts, "FORGET_DRAIN_S", 0)
        if hold == "pinned":
            accounts.save_mode("set", "work")
        else:
            accounts.save_session_leases([{"pid": os.getpid(), "label": "work", "updated_at": time.time()}])

        with pytest.raises(accounts.AccountsError):
            accounts.forget_account("work")

        assert self._stored()["work"] == self.WORK
        assert accounts.CONF_PATH.read_text() == CONF_TEXT

    def test_forget_waits_for_live_sessions_to_reroute(self, tmp_path, monkeypatch):
        self._paths(tmp_path, monkeypatch, {"work": self.WORK})
        profile = accounts.ensure_native_profile("work", self.WORK)
        accounts.save_session_leases([{"pid": os.getpid(), "label": "work", "updated_at": time.time()}])
        seen_while_draining: list[tuple[bool, bool]] = []

        def supervisor_reroutes(_seconds):
            seen_while_draining.append(
                (accounts.account_stored("work"), (profile / ".credentials.json").exists())
            )
            accounts.save_session_leases([{"pid": os.getpid(), "label": "other", "updated_at": time.time()}])

        # Swap only accounts' own clock: subprocess.run sleeps on the shared time module while its child runs.
        clock = types.SimpleNamespace(**vars(time))
        clock.sleep = supervisor_reroutes
        monkeypatch.setattr(accounts, "time", clock)

        accounts.forget_account("work")

        assert seen_while_draining == [(False, True)]
        assert "work" not in self._stored()
        assert not (profile / ".credentials.json").exists()

    def test_an_unreadable_store_does_not_read_as_a_removal(self, tmp_path, monkeypatch):
        self._paths(tmp_path, monkeypatch, {})
        accounts.BLOBS_PATH.write_text("{not json")

        assert accounts.account_stored("work")

    def test_forget_removes_the_login_and_keeps_the_profile(self, tmp_path, monkeypatch, capsys):
        self._paths(tmp_path, monkeypatch, {"work": self.WORK, "other": self.OTHER})
        profile = accounts.ensure_native_profile("work", self.WORK)
        credentials = {**json.loads(self.WORK["blob"]), "mcpOAuth": _mcp_login("linear")}
        (profile / ".credentials.json").write_text(json.dumps(credentials))
        (profile / ".claude.json").write_text(json.dumps({"oauthAccount": {"emailAddress": "w@example.com"}}))
        self.keychain[accounts.profile_keychain_service("work")] = self.WORK["blob"]

        accounts.cmd_forget(types.SimpleNamespace(label="work"))

        assert capsys.readouterr().out == "forgot work\n"
        assert self._stored() == {"other": self.OTHER}
        assert self.deleted == [accounts.profile_keychain_service("work")]
        assert profile.is_dir()
        assert json.loads((profile / ".credentials.json").read_text()) == {"mcpOAuth": _mcp_login("linear")}
        assert "oauthAccount" not in json.loads((profile / ".claude.json").read_text())
        assert [pair[0] for pair in accounts.load_label_pairs()] == ["other"]

    def test_forget_removes_a_credentials_file_with_no_mcp_logins(self, tmp_path, monkeypatch):
        self._paths(tmp_path, monkeypatch, {"work": self.WORK})
        profile = accounts.ensure_native_profile("work", self.WORK)

        accounts.forget_account("work")

        assert not (profile / ".credentials.json").exists()

    def test_forget_completes_while_the_collector_runs(self, tmp_path, monkeypatch, capsys):
        self._paths(tmp_path, monkeypatch, {"work": self.WORK})

        def collector_running():
            raise accounts.AccountsError("account collector is already running")

        monkeypatch.setattr(accounts, "poll_and_write_snapshot", collector_running)

        accounts.cmd_forget(types.SimpleNamespace(label="work"))

        assert capsys.readouterr().out == "forgot work\n"

    def test_move_to_imports_there_then_forgets_here_even_with_a_live_session(self, tmp_path, monkeypatch, capsys):
        self._paths(tmp_path, monkeypatch, {"work": self.WORK})
        accounts.save_session_leases([{"pid": os.getpid(), "label": "work", "updated_at": time.time()}])
        calls = self._ssh(monkeypatch, self._done(stdout="imported work\n"))
        forgotten: list[str] = []
        monkeypatch.setattr(accounts, "forget_account", forgotten.append)

        accounts.cmd_move(types.SimpleNamespace(label="work", to="remote-host", from_host=None))

        assert [call["argv"] for call in calls] == [
            ["ssh", "-o", "BatchMode=yes", "remote-host", f"ACCOUNTS_MOVE=1 {REMOTE} import"]
        ]
        assert json.loads(calls[0]["input"])["entry"] == self.WORK
        assert forgotten == ["work"]
        assert capsys.readouterr().out == "imported work\nforgot work\n"

    def test_failed_remote_import_leaves_the_account_here(self, tmp_path, monkeypatch):
        self._paths(tmp_path, monkeypatch, {"work": self.WORK})
        profile = accounts.ensure_native_profile("work", self.WORK)
        self._ssh(monkeypatch, self._done(returncode=1, stderr="accounts: 'work' already holds a different account"))

        with pytest.raises(accounts.AccountsError, match="already holds a different account"):
            accounts.cmd_move(types.SimpleNamespace(label="work", to="remote-host", from_host=None))

        assert self._stored()["work"] == self.WORK
        assert accounts.CONF_PATH.read_text() == CONF_TEXT
        assert (profile / ".credentials.json").read_text() == self.WORK["blob"]

    def test_move_from_imports_here_then_forgets_there(self, tmp_path, monkeypatch, capsys):
        self._paths(tmp_path, monkeypatch, {})
        calls = self._ssh(
            monkeypatch,
            self._done(stdout=json.dumps(self._payload()) + "\n"),
            self._done(stdout="forgot work\n"),
        )

        accounts.cmd_move(types.SimpleNamespace(label="work", to=None, from_host="remote-host"))

        assert [call["argv"][-1] for call in calls] == [
            f"ACCOUNTS_MOVE=1 {REMOTE} export work",
            f"{REMOTE} forget work",
        ]
        assert self._stored()["work"] == self.WORK
        assert (accounts.PROFILES_PATH / "work" / ".credentials.json").read_text() == self.WORK["blob"]
        assert capsys.readouterr().out == "imported work\nforgot work\n"

    def test_move_from_keeps_the_remote_account_when_the_local_import_fails(self, tmp_path, monkeypatch):
        self._paths(tmp_path, monkeypatch, {})
        self.keychain[accounts.profile_keychain_service("work")] = _live_blob("earlier-token")
        monkeypatch.setattr(accounts, "kc_delete", lambda _service: False)
        calls = self._ssh(monkeypatch, self._done(stdout=json.dumps(self._payload())))

        with pytest.raises(accounts.AccountsError):
            accounts.cmd_move(types.SimpleNamespace(label="work", to=None, from_host="remote-host"))

        assert [call["argv"][-1].split()[-2:] for call in calls] == [["export", "work"]]


class TestBoxLogin:
    CODE = "fake-code#fake-state"
    URL = "https://claude.com/cai/oauth/authorize?code=true&client_id=fake&state=fake"
    URL_PANE = f"Browser didn't open? Use the url below to sign in:\n\n{URL}\n\nPaste code here if prompted >"
    BOARD = (
        "  label        email                                5h     7d  fable\n"
        "  work         w@example.com                        12%     3%      —\n"
    )

    def _box(self, monkeypatch, panes, *, tty=True):
        calls: list[dict] = []

        def run(argv, **kwargs):
            assert argv[:3] == ["ssh", "-o", "BatchMode=yes"]
            command = argv[-1]
            calls.append({"command": command, "input": kwargs.get("input")})
            if "capture-pane" in command:
                return subprocess.CompletedProcess([], 0, panes.pop(0) if len(panes) > 1 else panes[0], "")
            if command.endswith("register work"):
                return subprocess.CompletedProcess([], 0, "registered work: w@example.com\n", "")
            if command.endswith(" ls"):
                return subprocess.CompletedProcess([], 0, self.BOARD, "")
            return subprocess.CompletedProcess([], 0, "", "")

        monkeypatch.setattr(accounts.subprocess, "run", run)
        monkeypatch.setattr(accounts, "retire_legacy_route_agent", lambda: None)
        monkeypatch.setattr(accounts.sys, "stdin", types.SimpleNamespace(isatty=lambda: tty))
        monkeypatch.setattr(accounts.getpass, "getpass", lambda _prompt: self.CODE)
        monkeypatch.setattr(accounts.time, "sleep", lambda _seconds: None)
        return calls

    def test_the_browser_code_reaches_the_box_login_over_stdin_and_the_login_is_registered(
        self, monkeypatch, capsys
    ):
        calls = self._box(monkeypatch, [self.URL_PANE, f"{self.URL_PANE}\naccounts-login-exit: 0"])

        accounts.main(["login", "--box", "box-host", "work"])

        out = capsys.readouterr().out
        assert self.URL in out
        assert "registered work: w@example.com\n" in out
        assert out.endswith("work         w@example.com                        12%     3%      —\n")
        assert all(self.CODE not in call["command"] for call in calls)
        fed = [call for call in calls if call["input"] == self.CODE]
        assert len(fed) == 1 and "tmux load-buffer" in fed[0]["command"]

    def test_a_failed_login_is_killed_and_not_registered(self, monkeypatch):
        calls = self._box(monkeypatch, [self.URL_PANE, f"{self.URL_PANE}\naccounts-login-exit: 1"])

        with pytest.raises(accounts.AccountsError, match="exited 1"):
            accounts.login_box("work", "box-host")

        commands = [call["command"] for call in calls]
        assert commands[-1] == "tmux kill-session -t accounts-login-work 2>/dev/null; true"
        assert not any(command.endswith("register work") for command in commands)

    def test_a_login_that_never_finishes_stops_waiting(self, monkeypatch):
        self._box(monkeypatch, [self.URL_PANE])
        monkeypatch.setattr(accounts, "LOGIN_DONE_WAIT_S", 0)
        sleeps: list[float] = []

        def sleep(seconds):
            sleeps.append(seconds)
            if len(sleeps) > 50:
                raise RuntimeError("never stopped waiting")

        monkeypatch.setattr(accounts.time, "sleep", sleep)

        with pytest.raises(accounts.AccountsError, match="the login result did not appear"):
            accounts.login_box("work", "box-host")

    def test_login_refuses_without_a_terminal(self, monkeypatch):
        calls = self._box(monkeypatch, [self.URL_PANE], tty=False)

        with pytest.raises(accounts.AccountsError, match="needs a terminal"):
            accounts.login_box("work", "box-host")

        assert calls == []

    @pytest.mark.parametrize(
        ("box", "sync", "expected"),
        [("box-host", ("sync-host",), "box-host"), (None, ("sync-host",), "sync-host"), (None, (), None)],
        ids=["configured-box", "first-sync-host", "nothing-configured"],
    )
    def test_a_bare_box_flag_logs_in_the_configured_box(
        self, tmp_path, monkeypatch, capsys, box, sync, expected
    ):
        monkeypatch.setattr(accounts, "CONF_PATH", tmp_path / "statusline.conf")
        monkeypatch.delenv("ACCOUNTS_BOX", raising=False)
        if box:
            monkeypatch.setenv("ACCOUNTS_BOX", box)
        monkeypatch.setattr(accounts, "sync_hosts", lambda: sync)
        monkeypatch.setattr(accounts, "retire_legacy_route_agent", lambda: None)
        logins: list[tuple[str, str]] = []
        monkeypatch.setattr(accounts, "login_box", lambda label, host: logins.append((label, host)))

        if expected is None:
            with pytest.raises(SystemExit):
                accounts.main(["login", "work", "--box"])
            assert "name the box" in capsys.readouterr().err
            assert logins == []
        else:
            accounts.main(["login", "work", "--box"])
            assert logins == [("work", expected)]


class TestBoardSchedule:
    @pytest.mark.parametrize(
        "text, days",
        [
            ("sat,sun,tue,fri", [2, 5, 6, 7]),
            ("mon-fri", [1, 2, 3, 4, 5]),
            ("fri-mon", [1, 5, 6, 7]),
            ("Wednesday", [3]),
        ],
    )
    def test_days_read_names_lists_and_wrapping_ranges(self, text, days):
        assert accounts.parse_schedule_days(text) == days

    def test_an_unknown_day_is_refused(self):
        with pytest.raises(accounts.AccountsError, match="unknown day"):
            accounts.parse_schedule_days("sat,funday")

    @pytest.mark.parametrize("text", ["22:00-02:00", "9-17", "10:00-10:00", "08:60-09:00"])
    def test_hours_outside_one_day_are_refused(self, text):
        with pytest.raises(accounts.AccountsError):
            accounts.parse_schedule_hours(text)

    def test_hours_may_end_at_midnight(self):
        assert accounts.parse_schedule_hours("20:00-24:00") == (1200, 1440)

    @pytest.mark.parametrize(
        "moment, expected",
        [
            (datetime(2026, 11, 9, 19, 59), None),
            (datetime(2026, 11, 9, 20, 0), 0),
            (datetime(2026, 11, 10, 9, 0), 1),
            (datetime(2026, 11, 10, 17, 0), 2),
            (datetime(2026, 11, 11, 0, 0), None),
        ],
    )
    def test_the_first_window_holding_now_wins(self, moment, expected):
        windows = [
            {"days": [1], "start": 1200, "end": 1440, "show": "all"},
            {"days": [2], "start": 540, "end": 1020, "show": ["work"]},
            {"days": [2], "start": 0, "end": 1440, "show": "all"},
        ]
        assert accounts.active_board_window(windows, moment) == expected

    def test_the_command_adds_removes_and_clears_windows(self, tmp_path, monkeypatch, capsys):
        monkeypatch.setattr(accounts, "BOARD_SCHEDULE_PATH", tmp_path / "board-schedule.json")
        monkeypatch.setattr(accounts, "retire_legacy_route_agent", lambda: None)
        monkeypatch.setattr(accounts, "load_blobs", lambda: {"accounts": {"work": {}}})
        monkeypatch.setenv("STATUSLINE_TZ", "UTC")
        accounts.main(["schedule", "add", "sat,sun"])
        accounts.main(["schedule", "add", "mon-fri", "09:00-17:00", "--show", "work"])
        assert json.loads(accounts.BOARD_SCHEDULE_PATH.read_text())["windows"] == [
            {"days": [6, 7], "start": 0, "end": 1440, "show": "all"},
            {"days": [1, 2, 3, 4, 5], "start": 540, "end": 1020, "show": ["work"]},
        ]
        accounts.main(["schedule", "remove", "1"])
        assert [w["show"] for w in json.loads(accounts.BOARD_SCHEDULE_PATH.read_text())["windows"]] == [["work"]]
        capsys.readouterr()
        accounts.main(["schedule", "clear"])
        assert not accounts.BOARD_SCHEDULE_PATH.exists()
        assert "no board schedule" in capsys.readouterr().out

    def test_a_window_may_only_name_stored_accounts(self, tmp_path, monkeypatch, capsys):
        monkeypatch.setattr(accounts, "BOARD_SCHEDULE_PATH", tmp_path / "board-schedule.json")
        monkeypatch.setattr(accounts, "retire_legacy_route_agent", lambda: None)
        monkeypatch.setattr(accounts, "load_blobs", lambda: {"accounts": {"work": {}}})
        with pytest.raises(SystemExit):
            accounts.main(["schedule", "add", "mon", "--show", "work,wrok"])
        assert "no stored account named wrok" in capsys.readouterr().err
        assert not accounts.BOARD_SCHEDULE_PATH.exists()

    def test_the_board_zone_prefers_the_statusline_setting(self, tmp_path, monkeypatch):
        monkeypatch.setattr(accounts, "HOME", tmp_path)
        monkeypatch.setenv("TZ", "UTC")
        monkeypatch.setenv("STATUSLINE_TZ", "Asia/Tokyo")
        assert str(accounts.board_zone()) == "Asia/Tokyo"


LAST_CONF = 'ACCOUNTS_PACED="team-*"\nACCOUNTS_ROUTE_ORDER="max-*"\nACCOUNTS_LAST="max-3"\n'


class TestLastResort:
    """team-* paced and max-1 ordinary; max-3 is the last resort, though the route order puts max-* first."""

    def _board(self, tmp_path, monkeypatch, rows, *, conf=LAST_CONF, spent=(), sessions=None, seen_ago=None):
        """ROWS is label -> (five_hour, seven_day); a SPENT team has used its share of today."""
        board = {
            **{"team-1": (100.0, 40.0), "team-2": (100.0, 40.0), "max-1": (None, 100.0), "max-3": (None, 50.0)},
            **rows,
        }
        resets = {}
        for label, figures in board.items():
            resets |= TestPacedRouting._account(label, *figures, 3.0, seen_ago=(seen_ago or {}).get(label, 0.0))
        ledger = TestPacedRouting._spent_today({label: (board[label][1] - 5.0, 1.0) for label in spent}) if spent else None
        TestPacedRouting._board(None, tmp_path, monkeypatch, resets, conf=conf, ledger=ledger)
        leases = [
            {"pid": pid, "label": label}
            for label, count in (sessions or {}).items()
            for pid in range(count)
        ]
        monkeypatch.setattr(accounts, "load_session_leases", lambda *_args: leases)
        monkeypatch.setattr(accounts, "confirm_stale_candidate", lambda **_kw: False)
        return resets

    @staticmethod
    def _picked(**kwargs):
        picked = accounts.select_profile(**kwargs)
        return picked and picked["label"]

    def test_it_opens_once_every_other_account_is_at_a_wall(self, tmp_path, monkeypatch):
        self._board(tmp_path, monkeypatch, {"team-2": (accounts.HARD_WALL_PCT, 40.0)})

        assert self._picked() == "max-3"

    @pytest.mark.parametrize(
        ("rows", "spent"),
        [
            ({"team-2": (30.0, 40.0)}, ("team-1", "team-2")),
            ({"team-2": (accounts.RATE_CAP_PCT + 10.0, 40.0)}, ()),
        ],
        ids=["past-its-share-of-today", "past-the-ceiling-for-new-work"],
    )
    def test_a_team_account_with_quota_left_takes_the_work_first(self, tmp_path, monkeypatch, capsys, rows, spent):
        self._board(tmp_path, monkeypatch, rows, spent=spent)

        assert (self._picked(), TestPacedRouting._lead(None, capsys)) == ("team-2", "claude team-2")

    def test_a_stale_account_does_not_hold_back_a_team_past_its_share(self, tmp_path, monkeypatch):
        self._board(
            tmp_path,
            monkeypatch,
            {"team-2": (30.0, 40.0), "max-1": (None, 10.0)},
            spent=("team-1", "team-2"),
            seen_ago={"max-1": accounts.STALE_AFTER_S + 60},
        )

        assert self._picked() == "team-2"

    @pytest.mark.parametrize("unread", ["stale", "no-weekly-figure"])
    def test_a_reading_that_proves_nothing_keeps_it_closed(self, tmp_path, monkeypatch, unread):
        figures = {"stale": (100.0, 40.0), "no-weekly-figure": (10.0, None)}[unread]
        seen_ago = {"team-2": accounts.STALE_AFTER_S + 60} if unread == "stale" else {}
        self._board(tmp_path, monkeypatch, {"team-2": figures}, seen_ago=seen_ago)

        assert self._picked() is None
        assert accounts.any_authenticated_profile(avoid_labels={"team-1", "team-2", "max-1"}) is None

    def test_accounts_out_of_rotation_do_not_keep_it_closed(self, tmp_path, monkeypatch):
        # The poll skips a login that is gone, so its last reading is an old one.
        self._board(
            tmp_path,
            monkeypatch,
            {"team-1": (0.0, 1.0), "team-2": (0.0, 1.0)},
            seen_ago={"team-2": accounts.STALE_AFTER_S + 60},
        )
        monkeypatch.setattr(accounts, "excluded_labels", lambda: {"team-1"})
        monkeypatch.setattr(accounts, "entry_needs_login", lambda entry, _now: entry["email"] == "team-2@x")

        assert self._picked() == "max-3"

    def test_a_login_found_dead_at_the_pick_opens_it_in_the_same_pick(self, tmp_path, monkeypatch):
        self._board(tmp_path, monkeypatch, {"team-2": (0.0, 1.0)})
        monkeypatch.setattr(accounts, "save_blobs", lambda _blobs: None)
        monkeypatch.setattr(
            accounts, "verify_entry_auth", lambda label, *_args: "dead" if label == "team-2" else "ok"
        )

        assert self._picked() == "max-3"

    @pytest.mark.parametrize(
        ("conf", "picked"),
        [
            (LAST_CONF, None),
            (LAST_CONF.replace('"team-*"', '"team-* max-3"'), None),
            (LAST_CONF + 'ACCOUNTS_RUN_TO_WALL="max-3"\n', "max-3"),
        ],
        ids=["ordinary", "paced-too", "run-to-wall"],
    )
    def test_it_stops_at_90_percent_of_its_week_unless_run_to_its_wall(self, tmp_path, monkeypatch, conf, picked):
        self._board(tmp_path, monkeypatch, {"max-3": (None, accounts.SEVEN_DAY_CAP_PCT + 1)}, conf=conf)

        assert self._picked() == picked

    def test_a_conf_that_cannot_be_read_in_time_does_not_open_it(self, tmp_path, monkeypatch):
        self._board(tmp_path, monkeypatch, {"team-2": (30.0, 40.0), "max-3": (None, 5.0)})
        monkeypatch.setattr(accounts, "_read_conf_var", lambda _name: None)

        assert self._picked() == "team-2"

    def test_a_reset_sends_the_next_session_back_to_the_team_account(self, tmp_path, monkeypatch, capsys):
        resets = self._board(tmp_path, monkeypatch, {})
        assert (self._picked(), TestPacedRouting._lead(None, capsys)) == ("max-3", "claude max-3")

        reopened = datetime.fromtimestamp(time.time() - 30, tz=timezone.utc).isoformat()
        resets["team-1@x|org-team-1"] |= {"five_hour_reset": reopened, "last_seen": time.time() - 60}

        assert (self._picked(), TestPacedRouting._lead(None, capsys)) == ("team-1", "claude team-1")

    def test_a_fable_session_goes_to_it_once_open_and_not_to_a_walled_account(self, tmp_path, monkeypatch):
        resets = self._board(tmp_path, monkeypatch, {})
        for row in resets.values():
            row["fable_pct"] = 5.0

        assert self._picked(require_fable=True) == "max-3"

    def test_a_session_short_of_its_wall_never_leaves_for_it(self, tmp_path, monkeypatch):
        self._board(tmp_path, monkeypatch, {"team-1": (accounts.HARD_WALL_PCT + 1, 40.0)})

        assert accounts.handoff_target("team-1", require_fable=False) is None

    def test_a_session_that_needs_no_turn_is_not_placed_on_it(self, tmp_path, monkeypatch):
        self._board(tmp_path, monkeypatch, {})

        assert self._picked(to_last_resort=False) is None

    @pytest.mark.parametrize(
        ("sessions", "target"),
        [
            ({"team-1": 10, "team-2": 25}, "team-1"),
            ({"team-1": 26, "team-2": 25}, "team-2"),
            ({"team-1": 26, "team-2": 26}, None),
        ],
        ids=["the-emptier-one", "the-one-with-room", "no-room-for-another"],
    )
    def test_a_lane_goes_back_only_where_every_session_would_have_room(self, tmp_path, monkeypatch, sessions, target):
        self._board(tmp_path, monkeypatch, {"team-1": (0.0, 10.0), "team-2": (0.0, 10.0)}, sessions=sessions)

        back = self._picked(depart_from="max-3", room_per_session=accounts.RETURN_ROOM_PER_SESSION)

        assert back == target

    @pytest.mark.parametrize(
        ("label", "team_2", "due"),
        [("max-3", (0.0, 40.0), True), ("max-3", (100.0, 40.0), False), ("max-1", (0.0, 40.0), False)],
        ids=["another-has-quota", "the-others-are-out", "an-ordinary-account"],
    )
    def test_a_return_is_due_once_another_account_can_take_a_session(self, tmp_path, monkeypatch, label, team_2, due):
        self._board(tmp_path, monkeypatch, {"team-2": team_2})

        assert accounts.last_resort_return_due(label) is due

    @pytest.mark.parametrize(
        ("rows", "line"),
        [
            ({"team-2": (30.0, 40.0)}, "closed: team-2 still has quota"),
            ({"team-2": (10.0, None)}, "closed: no fresh reading of team-2"),
            ({}, "open: every other Claude account is at its wall, signed out or excluded"),
            ({"max-3": (None, 95.0)}, "closed: the others are out, and so is it"),
        ],
        ids=["quota-left", "unread", "open", "itself-out"],
    )
    def test_status_says_whether_it_is_open_and_why(self, tmp_path, monkeypatch, capsys, rows, line):
        self._board(tmp_path, monkeypatch, rows)

        accounts.cmd_status(types.SimpleNamespace())

        printed = capsys.readouterr().out.splitlines()
        assert [text for text in printed if text.startswith(f"last resort: max-3 — {line}")]

    def test_unset_leaves_the_route_order_as_it_was(self, tmp_path, monkeypatch, capsys):
        self._board(tmp_path, monkeypatch, {}, conf=LAST_CONF.replace('ACCOUNTS_LAST="max-3"\n', ""), spent=("team-1", "team-2"))

        accounts.cmd_status(types.SimpleNamespace())

        assert self._picked() == "max-3"
        assert "last resort" not in capsys.readouterr().out
