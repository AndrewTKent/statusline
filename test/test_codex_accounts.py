from __future__ import annotations

import base64
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

MODULE_PATH = Path(__file__).resolve().parents[1] / "bin" / "codex_accounts.py"
SPEC = importlib.util.spec_from_file_location("codex_accounts", MODULE_PATH)
assert SPEC is not None
codex_accounts = importlib.util.module_from_spec(SPEC)
assert SPEC.loader is not None
sys.modules[SPEC.name] = codex_accounts
SPEC.loader.exec_module(codex_accounts)


def week(used: float) -> dict[str, float]:
    return {"used_percent": used, "window_duration_mins": codex_accounts.WEEK_MINUTES}


def jwt(payload: dict[str, str]) -> str:
    encoded = base64.urlsafe_b64encode(json.dumps(payload).encode()).decode().rstrip("=")
    return f"x.{encoded}.y"


class CodexAccountsTest(unittest.TestCase):
    def test_explicit_label_preserves_capitalization(self) -> None:
        self.assertEqual(codex_accounts.clean_label("Sol"), "Sol")
        self.assertEqual(codex_accounts.clean_label("My Personal"), "My-Personal")

    def test_identity_comes_from_id_token_without_exposing_token(self) -> None:
        auth = {
            "auth_mode": "chatgpt",
            "tokens": {
                "id_token": jwt({"email": "dev@example.invalid"}),
                "account_id": "account-secret",
            },
        }

        identity = codex_accounts.identity_from_auth(auth)

        self.assertEqual(identity.email, "dev@example.invalid")
        self.assertEqual(identity.default_label, "dev")
        self.assertNotIn("id_token", repr(identity))
        self.assertNotIn("account-secret", repr(identity))

    def test_profile_shares_session_state_but_isolates_auth(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            shared = root / ".codex"
            profile = root / "profiles" / "personal"
            shared.mkdir()
            (shared / "config.toml").write_text('model = "gpt-5"\n')
            (shared / "state_5.sqlite").write_text("state")
            (shared / "auth.json").write_text('{"secret": true}\n')

            codex_accounts.ensure_profile(profile, shared)

            self.assertEqual((profile / "config.toml").resolve(), (shared / "config.toml").resolve())
            self.assertEqual((profile / "state_5.sqlite").resolve(), (shared / "state_5.sqlite").resolve())
            self.assertFalse((profile / "auth.json").exists())

    def test_profile_directory_created_before_shared_is_folded_in(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            shared = root / ".codex"
            profile = root / "profiles" / "personal"
            (profile / "mcp-oauth-locks").mkdir(parents=True)
            (profile / "mcp-oauth-locks" / "file-store.lock").write_text("")
            (shared / "mcp-oauth-locks").mkdir(parents=True)
            (shared / "mcp-oauth-locks" / "abc.lock").write_text("")

            codex_accounts.ensure_profile(profile, shared)

            self.assertTrue((profile / "mcp-oauth-locks").is_symlink())
            self.assertEqual((profile / "mcp-oauth-locks").resolve(), (shared / "mcp-oauth-locks").resolve())
            self.assertEqual(
                sorted(p.name for p in (shared / "mcp-oauth-locks").iterdir()), ["abc.lock", "file-store.lock"]
            )

    def test_profile_lock_file_created_before_shared_is_folded_in(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            shared = root / ".codex"
            profile = root / "profiles" / "personal"
            profile.mkdir(parents=True)
            shared.mkdir(parents=True)
            (profile / ".sqlite-maintenance.lock").write_text("")
            (shared / ".sqlite-maintenance.lock").write_text("")

            codex_accounts.ensure_profile(profile, shared)

            self.assertTrue((profile / ".sqlite-maintenance.lock").is_symlink())
            self.assertEqual(
                (profile / ".sqlite-maintenance.lock").resolve(), (shared / ".sqlite-maintenance.lock").resolve()
            )

    def test_profile_file_differing_from_shared_still_refuses(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            shared = root / ".codex"
            profile = root / "profiles" / "personal"
            profile.mkdir(parents=True)
            shared.mkdir(parents=True)
            (profile / "installation_id").write_text("mine")
            (shared / "installation_id").write_text("theirs")

            with self.assertRaises(codex_accounts.AccountsError):
                codex_accounts.ensure_profile(profile, shared)

    def test_profile_entry_colliding_with_shared_still_refuses(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            shared = root / ".codex"
            profile = root / "profiles" / "personal"
            (profile / "locks").mkdir(parents=True)
            (profile / "locks" / "same.lock").write_text("mine")
            (shared / "locks").mkdir(parents=True)
            (shared / "locks" / "same.lock").write_text("theirs")

            with self.assertRaises(codex_accounts.AccountsError):
                codex_accounts.ensure_profile(profile, shared)

            self.assertEqual((shared / "locks" / "same.lock").read_text(), "theirs")
            self.assertEqual((profile / "locks" / "same.lock").read_text(), "mine")

    def test_pick_account_uses_lowest_binding_usage(self) -> None:
        now = time.time()
        accounts = {
            "work": {"home": "/tmp/work"},
            "personal": {"home": "/tmp/personal"},
        }
        usage = {
            "work": {
                "fetched_at": now,
                "rate_limits": {
                    "primary": {"used_percent": 35},
                    "secondary": week(80),
                },
            },
            "personal": {
                "fetched_at": now,
                "rate_limits": {
                    "primary": {"used_percent": 45},
                    "secondary": week(50),
                },
            },
        }

        self.assertEqual(
            codex_accounts.pick_account(accounts, usage, {"mode": "auto"}, now=now),
            "personal",
        )

    def test_an_account_past_its_short_limit_routes_on_its_prepaid_balance_after_plan_headroom(self) -> None:
        now = time.time()
        accounts = {"spent": {"home": "/tmp/spent"}, "fresh": {"home": "/tmp/fresh"}}
        usage = {
            "spent": {"fetched_at": now, "rate_limits": {"primary": {"used_percent": 100}, "secondary": week(40),
                                                        "credits": {"has_credits": True, "balance": "45466.05"}}},
            "fresh": {"fetched_at": now, "rate_limits": {"primary": week(90)}},
        }
        self.assertEqual(codex_accounts.pick_account(accounts, usage, {"mode": "auto"}, now=now), "fresh")

        del accounts["fresh"]
        self.assertEqual(codex_accounts.pick_account(accounts, usage, {"mode": "auto"}, now=now), "spent")

        usage["spent"]["rate_limits"]["spend_control_reached"] = True
        self.assertIsNone(codex_accounts.pick_account(accounts, usage, {"mode": "auto"}, now=now))

    def test_workspace_credits_with_no_prepaid_balance_never_route_past_the_short_limit(self) -> None:
        now = time.time()
        accounts = {"team": {"home": "/tmp/team"}}
        usage = {"team": {"fetched_at": now, "rate_limits": {"primary": {"used_percent": 100}, "secondary": week(40),
                                                            "credits": {"has_credits": True, "balance": None}}}}
        self.assertIsNone(codex_accounts.pick_account(accounts, usage, {"mode": "auto"}, now=now))

    def test_set_mode_selects_the_pin_even_when_another_account_is_fresher(self) -> None:
        now = time.time()
        accounts = {"work": {"home": "/tmp/work"}, "personal": {"home": "/tmp/personal"}}
        usage = {
            "work": {"fetched_at": now, "rate_limits": {"primary": week(98)}},
            "personal": {"fetched_at": now, "rate_limits": {"primary": week(1)}},
        }

        self.assertEqual(
            codex_accounts.pick_account(
                accounts,
                usage,
                {"mode": "set", "label": "work"},
                now=now,
            ),
            "work",
        )

    def test_no_mode_or_credit_picks_an_account_past_its_week(self) -> None:
        now = time.time()
        accounts = {"team": {"home": "/tmp/team"}}
        limits = {"primary": week(99), "credits": {"has_credits": True, "balance": "45466.05"}}
        for mode in ({"mode": "auto"}, {"mode": "set", "label": "team"}):
            with self.subTest(mode=mode):
                usage = {"team": {"fetched_at": now, "rate_limits": limits}}
                self.assertIsNone(codex_accounts.pick_account(accounts, usage, mode, now=now))

    def test_an_account_whose_week_is_not_read_is_never_picked(self) -> None:
        now = time.time()
        accounts = {"team": {"home": "/tmp/team"}}
        unread = {"fetched_at": now, "rate_limits": {"primary": {"used_percent": 5, "window_duration_mins": 300}}}
        failed = {"fetched_at": now, "error": "Codex app-server did not return rate limits"}
        stale = {"fetched_at": now - codex_accounts.USAGE_MAX_AGE_S - 1, "rate_limits": {"primary": week(5)}}
        for mode in ({"mode": "auto"}, {"mode": "set", "label": "team"}):
            for row in (unread, failed, stale):
                with self.subTest(mode=mode, row=row):
                    self.assertIsNone(codex_accounts.pick_account(accounts, {"team": row}, mode, now=now))

    def test_poll_account_records_app_server_rate_limits(self) -> None:
        result = {
            "rateLimits": {
                "planType": "pro",
                "primary": {"usedPercent": 41, "resetsAt": 2_000_000_000},
            },
            "rateLimitResetCredits": {
                "availableCount": 2,
                "credits": [
                    {"status": "available", "expiresAt": 2_100_000_000},
                    {"status": "redeemed", "expiresAt": 2_050_000_000},
                    {"status": "available", "expiresAt": 2_090_000_000},
                ],
            },
        }
        with tempfile.TemporaryDirectory() as tmpdir:
            home = Path(tmpdir)
            (home / "auth.json").write_text("{}\n")
            with mock.patch.object(codex_accounts, "read_rate_limits", return_value=result):
                row = codex_accounts.poll_account("work", {"home": str(home)}, "/usr/bin/codex")

        self.assertEqual(row["rate_limits"]["plan_type"], "pro")
        self.assertEqual(row["rate_limits"]["primary"]["used_percent"], 41)
        self.assertEqual(row["reset_credits"], {"count": 2, "expires_at": [2_090_000_000, 2_100_000_000]})
        self.assertNotIn("home", row)

    def test_a_failed_poll_keeps_the_last_good_reading_beside_its_error(self) -> None:
        good = {"fetched_at": 100.0, "rate_limits": {"primary": {"used_percent": 20}}}
        failed = {"fetched_at": 200.0, "error": "Codex app-server did not return rate limits"}
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            with (
                mock.patch.object(codex_accounts, "ROOT", root),
                mock.patch.object(codex_accounts, "LOCK_PATH", root / "accounts.lock"),
                mock.patch.object(codex_accounts, "USAGE_PATH", root / "usage.json"),
                mock.patch.object(codex_accounts, "poll_account", side_effect=[good, failed, failed]),
            ):
                for _ in range(3):
                    codex_accounts.poll_all({"work": {}}, binary="/usr/bin/codex")
                row = codex_accounts.load_usage()["work"]

        self.assertEqual(row, {**failed, "last_good": good})

    def test_poll_account_refuses_a_home_holding_another_account(self) -> None:
        auth = {"tokens": {"id_token": jwt({"email": "other@example.invalid"}), "account_id": "other"}}
        with tempfile.TemporaryDirectory() as tmpdir:
            home = Path(tmpdir)
            (home / "auth.json").write_text(json.dumps(auth))
            with mock.patch.object(codex_accounts, "read_rate_limits") as read:
                row = codex_accounts.poll_account(
                    "work", {"home": str(home), "account_id": "work"}, "/usr/bin/codex"
                )

        read.assert_not_called()
        self.assertEqual(row["error"], "home holds other@example.invalid, not this one")
        self.assertNotIn("rate_limits", row)

    def test_session_hook_binds_thread_to_routed_label(self) -> None:
        hook = MODULE_PATH.with_name("codex-account-session.py")
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            state = root / "router-state.json"
            mapping = root / "thread-accounts"
            env = os.environ.copy()
            env.update(
                {
                    "CODEX_ACCOUNT_ROUTER_STATE": str(state),
                    "CODEX_ACCOUNTS_THREAD_DIR": str(mapping),
                    "CODEX_ROUTED_LABEL": "personal",
                }
            )
            payload = {
                "session_id": "019f0000-0000-7000-8000-000000000000",
                "transcript_path": "/tmp/rollout.jsonl",
                "cwd": "/tmp/project",
                "model": "gpt-5.6",
            }

            subprocess.run(
                [sys.executable, str(hook)],
                input=json.dumps(payload),
                text=True,
                check=True,
                env=env,
            )

            self.assertEqual(json.loads(state.read_text())["session_id"], payload["session_id"])
            thread = json.loads((mapping / f"{payload['session_id']}.json").read_text())
            self.assertEqual(thread["label"], "personal")
            self.assertNotIn("token", json.dumps(thread).lower())


if __name__ == "__main__":
    unittest.main()
