"""Backend tests (stdlib unittest, no network).

Run with Hermes's own Python (it ships fastapi/httpx):
    HERMES_HOME=$HOME/.hermes ~/.hermes/tools/python-3.14.9+*/bin/python3 -I tests/test_plugin_api.py
"""
import importlib.util
import json
import os
import sys
import tempfile
import time
import types
import unittest
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path.home() / ".hermes" / "hermes-agent"))
# Tests drive real Hermes code with fake credentials: never let it see the real home.
os.environ["HERMES_HOME"] = tempfile.mkdtemp(prefix="usage-meters-test-")
import hermes_bootstrap  # noqa: F401,E402

_spec = importlib.util.spec_from_file_location(
    "plugin_api", Path(__file__).resolve().parents[1] / "dashboard" / "plugin_api.py")
assert _spec is not None and _spec.loader is not None
api = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(api)

AGY_JSON = json.dumps({
    "status": "SUCCESS",
    "response": "Gemini Models\tWeekly Limit Remaining\t87%\t2026-12-19T22:56:26Z\n",
    "command": {"name": "usage", "data": {"groups": [
        {"name": "Gemini Models", "buckets": [
            {"id": "gemini-weekly", "name": "Weekly Limit Remaining", "window": "weekly",
             "remaining_fraction": 0.87, "reset_time": "2026-12-19T22:56:26Z"},
            {"id": "gemini-5h", "name": "Five Hour Limit Remaining", "window": "5h",
             "remaining_fraction": 0.96, "reset_time": "2026-12-14T22:19:57Z"}]},
        {"name": "Claude and GPT models", "buckets": [
            {"id": "3p-5h", "name": "Five Hour Limit Remaining", "window": "5h", "remaining_fraction": 1}]},
    ]}},
})


class ParseAgy(unittest.TestCase):
    def test_json_groups(self):
        windows = api.parse_agy_usage("noise\n" + AGY_JSON + "\n")
        self.assertEqual(len(windows), 3)
        five = next(w for w in windows if w["kind"] == "five_hour" and w["group"] == "Gemini")
        self.assertAlmostEqual(five["used_percent"], 4.0, places=1)
        self.assertEqual(five["resets_at"], datetime(2026, 12, 14, 22, 19, 57, tzinfo=timezone.utc).timestamp())
        third_party = next(w for w in windows if w["group"] == "Claude & GPT")
        self.assertEqual(third_party["used_percent"], 0.0)
        self.assertIsNone(third_party["resets_at"])

    def test_tsv_fallback(self):
        payload = json.dumps({"response": "Gemini Models\tFive Hour Limit Remaining\t90%\t2026-12-14T22:00:00Z\n"})
        windows = api.parse_agy_usage(payload)
        self.assertEqual(windows[0]["kind"], "five_hour")
        self.assertAlmostEqual(windows[0]["used_percent"], 10.0)

    def test_garbage(self):
        self.assertIsNone(api.parse_agy_usage("not json"))
        self.assertIsNone(api.parse_agy_usage("{}"))


class Normalize(unittest.TestCase):
    def _snapshot(self, windows, plan=None, reason=None):
        return types.SimpleNamespace(windows=windows, plan=plan, unavailable_reason=reason)

    def _w(self, label, used, scope="account"):
        return types.SimpleNamespace(
            label=label, used_percent=used, reset_at=datetime(2026, 12, 21, tzinfo=timezone.utc), scope=scope)

    def test_anthropic_windows(self):
        snap = self._snapshot([self._w("Current session", 29.0), self._w("Current week", 17.0),
                               self._w("Opus week", 55.0, "model")])
        entry = api.snapshot_to_entry("anthropic", snap)
        self.assertEqual([w["kind"] for w in entry["windows"]], ["five_hour", "weekly", "weekly_model"])
        self.assertEqual(entry["windows"][2]["label"], "Opus")
        self.assertEqual(entry["primary"], entry["windows"][0]["key"])  # only account-scoped windows count

    def test_codex_plan(self):
        entry = api.snapshot_to_entry(
            "openai", self._snapshot([self._w("Session", 18.0), self._w("Weekly", 20.0)], plan="Plus"))
        self.assertEqual(entry["plan"], "Plus")
        self.assertEqual(entry["windows"][1]["kind"], "weekly")

    def test_codex_rate_limit_keeps_the_meter(self):
        entry = api.snapshot_to_entry("openai", self._snapshot([], reason="Rate limited; retry after 5m"))
        self.assertEqual(entry["status"], "error")

    def test_unavailable(self):
        entry = api.snapshot_to_entry("anthropic", self._snapshot([], reason="API key"))
        self.assertEqual(entry["status"], "unavailable")

    def test_percent_clamped(self):
        self.assertEqual(api._window("k", "weekly", "x", 140.0, None)["used_percent"], 100.0)
        self.assertEqual(api._window("k", "weekly", "x", -3.0, None)["used_percent"], 0.0)


FIXTURE = json.loads((Path(__file__).parent / "fixtures" / "anthropic_usage_1pct.json").read_text())
FAKE_TOKEN = "sk-ant-oat01-fake-test-token"


def payload(**changes):
    data = json.loads(json.dumps(FIXTURE))
    data.update(changes)
    return data


class AnthropicThroughHermes(unittest.TestCase):
    """The whole path with the real Hermes fetcher; only the token and the HTTP GET are fake."""

    def fetch(self, response=None, error=None, token=FAKE_TOKEN):
        from unittest import mock

        import agent.account_usage as au

        def get(_token):
            if error is not None:
                raise error
            return response

        with mock.patch.object(au, "resolve_anthropic_token", return_value=token), \
                mock.patch.object(au, "_refresh_anthropic_usage_token", return_value=None), \
                mock.patch.object(au, "_get_anthropic_usage_payload", side_effect=get):
            return api._fetch_anthropic()

    def used(self, entry):
        return {(w["kind"], w["label"]): w["used_percent"] for w in entry["windows"]}

    def http_error(self, code, headers=None):
        import httpx

        request = httpx.Request("GET", "https://api.anthropic.com/api/oauth/usage")
        response = httpx.Response(code, headers=headers or {}, request=request)
        return httpx.HTTPStatusError("x", request=request, response=response)

    def test_one_percent_is_not_shown_as_exhausted(self):
        entry = self.fetch(payload())
        self.assertEqual(entry["status"], "ok")
        self.assertEqual([w["used_percent"] for w in entry["windows"]], [1.0, 0.0, 0.0])

    def test_model_scoped_weekly_comes_from_limits(self):
        entry = self.fetch(payload())
        fable = entry["windows"][2]
        self.assertEqual((fable["kind"], fable["label"], fable["scope"]), ("weekly_model", "Fable", "model"))

    def test_real_exhaustion_is_still_100(self):
        data = payload()
        data["five_hour"]["utilization"] = data["limits"][0]["percent"] = 100
        self.assertEqual(self.fetch(data)["windows"][0]["used_percent"], 100.0)

    def test_flat_fields_without_limits(self):
        data = payload(limits=None)
        self.assertEqual([w["used_percent"] for w in self.fetch(data)["windows"]], [1.0, 0.0])

    def test_disagreeing_fields_are_unknown_not_guessed(self):
        data = payload()
        data["limits"][0]["percent"] = 100  # flat field says 1
        entry = self.fetch(data)
        self.assertIsNone(entry["windows"][0]["used_percent"])
        self.assertEqual(entry["primary"], entry["windows"][0]["key"])  # stays on the 5 h window: shows "—"

    def test_nonsense_values_are_unknown(self):
        for bad in (None, "100", True, float("nan"), -1, 10000):
            data = payload(limits=None)
            data["five_hour"]["utilization"] = bad
            windows = self.fetch(data)["windows"]
            five = [w["used_percent"] for w in windows if w["kind"] == "five_hour"]
            self.assertIn(five, ([], [None]), bad)

    def test_unrecognised_shape_is_an_error(self):
        entry = self.fetch({"quota": {"used": 1}})
        self.assertEqual((entry["status"], entry["windows"]), ("error", []))

    def test_rate_limit_is_an_error_with_retry_delay(self):
        entry = self.fetch(error=self.http_error(429, {"retry-after": "600"}))
        self.assertEqual((entry["status"], entry["windows"]), ("error", []))
        self.assertGreaterEqual(entry["retry_after_s"], 590)

    def test_http_failure_is_an_error(self):
        for code in (401, 500, 529):
            entry = self.fetch(error=self.http_error(code))
            self.assertEqual((entry["status"], entry["windows"]), ("error", []), code)

    def test_no_credential(self):
        self.assertEqual(self.fetch(token=None)["status"], "not_configured")


class SnapshotOnlyFallback(unittest.TestCase):
    """A Hermes that no longer hands us the response: its 100 may be a 1, so it is unknown."""

    def test_ambiguous_100_is_unknown(self):
        reset = datetime(2026, 12, 21, tzinfo=timezone.utc)
        windows = [types.SimpleNamespace(label="Current session", used_percent=100.0, reset_at=reset, scope="account"),
                   types.SimpleNamespace(label="Current week", used_percent=40.0, reset_at=reset, scope="account")]
        entry = api.anthropic_fallback_entry(
            types.SimpleNamespace(windows=windows, plan=None, unavailable_reason=None))
        self.assertEqual([w["used_percent"] for w in entry["windows"]], [None, 40.0])


class Staleness(unittest.TestCase):
    def setUp(self):
        from unittest import mock

        api._SLOTS.clear()
        self._orig = api.FETCHERS["anthropic"]
        self._pool_patch = mock.patch.object(
            api, "discover_accounts", return_value=[api._AccountRef("anthropic", None, None)],
        )
        self._pool_patch.start()

    def tearDown(self):
        self._pool_patch.stop()
        api.FETCHERS["anthropic"] = self._orig

    def good(self, used=80.0, resets_in=3600.0):
        return api._entry("anthropic", "ok", windows=[
            api._window("a", "five_hour", "s", used, time.time() + resets_in)])

    def run_refresh(self, result):
        api.FETCHERS["anthropic"] = lambda: result
        home = api._current_home()
        api._refresh(home, "anthropic")
        return api._slot(home, "anthropic")

    def test_value_from_a_finished_window_is_dropped(self):
        self.run_refresh(self.good(used=100.0, resets_in=-60))
        api.FETCHERS["anthropic"] = lambda: api._entry("anthropic", "error", message="down")
        view = api.provider_view("anthropic")
        self.assertIsNone(view["windows"][0]["used_percent"])

    def test_retry_after_is_honoured(self):
        calls = []
        slot = self.run_refresh({**api._entry("anthropic", "error", message="429"), "retry_after_s": 900})
        api.FETCHERS["anthropic"] = lambda: calls.append(1)
        slot.data["checked_at"] = time.time() - 600
        api.provider_view("anthropic", force=True)
        time.sleep(0.1)
        self.assertEqual(calls, [])

    def test_brief_credential_gap_keeps_the_meter(self):
        self.run_refresh(self.good())
        slot = self.run_refresh(api._entry("anthropic", "not_configured"))
        self.assertEqual((slot.data["status"], slot.data["stale"]), ("ok", True))

    def test_long_credential_gap_removes_the_meter(self):
        slot = self.run_refresh(self.good())
        slot.data["fetched_at"] -= 3600
        slot = self.run_refresh(api._entry("anthropic", "not_configured"))
        self.assertEqual(slot.data["status"], "not_configured")


class Cache(unittest.TestCase):
    def setUp(self):
        self.calls = {"n": 0}

        def fake():
            self.calls["n"] += 1
            return api._entry("google", "ok", windows=[api._window("g", "five_hour", "Gemini", 10, None)])

        self._orig = api.FETCHERS["google"]
        api.FETCHERS["google"] = fake
        api._SLOTS.clear()

    def tearDown(self):
        api.FETCHERS["google"] = self._orig

    def _wait(self):
        deadline = time.time() + 5
        while time.time() < deadline:
            view = api.provider_view("google")
            if view["status"] != "loading":
                return view
            time.sleep(0.02)
        self.fail("timeout")

    def test_loading_then_cached(self):
        self.assertEqual(api.provider_view("google")["status"], "loading")
        view = self._wait()
        self.assertEqual(view["status"], "ok")
        for _ in range(5):
            api.provider_view("google")
        self.assertEqual(self.calls["n"], 1)  # 300 s TTL: no further calls

    def test_force_is_rate_limited(self):
        self._wait()
        api.provider_view("google", force=True)  # right after a fetch: ignored
        time.sleep(0.1)
        self.assertEqual(self.calls["n"], 1)

    def test_error_keeps_last_good_value(self):
        self._wait()
        api.FETCHERS["google"] = lambda: api._entry("google", "error", message="boom")
        slot = api._slot(api._current_home(), "google")
        slot.data["checked_at"] = 0  # force expiry
        api.provider_view("google")
        deadline = time.time() + 5
        while time.time() < deadline and not slot.data.get("stale"):
            time.sleep(0.02)
        self.assertTrue(slot.data["stale"])
        self.assertEqual(slot.data["status"], "ok")


class MultiAccount(unittest.TestCase):
    def setUp(self):
        api._SLOTS.clear()
        self._orig_anthropic = api.FETCHERS["anthropic"]
        self._orig_openai = api.FETCHERS["openai"]
        self._orig_google = api.FETCHERS["google"]

    def tearDown(self):
        api.FETCHERS["anthropic"] = self._orig_anthropic
        api.FETCHERS["openai"] = self._orig_openai
        api.FETCHERS["google"] = self._orig_google

    def _entry(self, eid, label, token, *, auth_type="oauth", priority=0, last_status="ok", base_url=None):
        return types.SimpleNamespace(
            id=eid, label=label, auth_type=auth_type, priority=priority,
            last_status=last_status, runtime_api_key=token, runtime_base_url=base_url,
        )

    def _codex_jwt(self, account_id, user_id, extra="a"):
        import base64

        def b64(obj):
            return base64.urlsafe_b64encode(json.dumps(obj).encode()).rstrip(b"=").decode()

        return f"{b64({'alg': 'none'})}.{b64({'https://api.openai.com/auth': {'chatgpt_account_id': account_id, 'chatgpt_user_id': user_id}, 'jti': extra})}.sig"

    def _patch_pool(self, mapping):
        from unittest import mock

        class FakePool:
            def __init__(self, rows):
                self._rows = rows

            def entries(self):
                return list(self._rows)

        return mock.patch("agent.credential_pool.load_pool", side_effect=lambda slug: FakePool(mapping.get(slug, [])))

    def test_google_is_never_pooled(self):
        with self._patch_pool({"google": [self._entry("g1", "a", "tok1"), self._entry("g2", "b", "tok2")]}) as loader:
            refs = api.discover_accounts("google")
        loader.assert_not_called()
        self.assertEqual(len(refs), 1)
        self.assertIsNone(refs[0].account_label)
        self.assertFalse(refs[0].explicit)

    def test_single_oauth_entry_uses_implicit_fetch(self):
        rows = [
            self._entry("a1", "personal", "tok-1", priority=0),
            self._entry("k1", "api", "sk-ant-api-1", auth_type="api_key", priority=1),
        ]
        with self._patch_pool({"anthropic": rows}):
            refs = api.discover_accounts("anthropic")
        self.assertEqual(len(refs), 1)
        self.assertEqual((refs[0].account_id, refs[0].account_label, refs[0].explicit), ("a1", "personal", False))

    def test_dead_entry_skipped_exhausted_entry_kept(self):
        rows = [
            self._entry("d1", "revoked", "tok-dead", last_status="dead", priority=0),
            self._entry("e1", "cooling", "tok-1", last_status="exhausted", priority=1),
            self._entry("o1", "backup", "tok-2", last_status="ok", priority=2),
        ]
        with self._patch_pool({"anthropic": rows}):
            refs = api.discover_accounts("anthropic")
        self.assertEqual([r.account_label for r in refs], ["cooling", "backup"])
        self.assertTrue(all(r.explicit for r in refs))

    def test_multiple_entries_sorted_by_priority_and_deduped(self):
        rows = [
            self._entry("b", "claude_code", "tok-b", priority=1),
            self._entry("a", "hcnogueira", "tok-a", priority=0),
            self._entry("c", "dup_of_a", "tok-a", priority=2),
        ]
        with self._patch_pool({"anthropic": rows}):
            refs = api.discover_accounts("anthropic")
        self.assertEqual([(r.account_id, r.account_label) for r in refs], [("a", "hcnogueira"), ("b", "claude_code")])

    def test_codex_dedupes_same_principal_keeps_distinct(self):
        t1 = self._codex_jwt("acct-1", "user-1", extra="one")
        t1_dup = self._codex_jwt("acct-1", "user-1", extra="two")
        t2 = self._codex_jwt("acct-2", "user-2", extra="three")
        rows = [
            self._entry("1", "primary", t1, priority=0),
            self._entry("2", "alias", t1_dup, priority=1),
            self._entry("3", "work", t2, priority=2),
        ]
        with self._patch_pool({"openai-codex": rows}):
            refs = api.discover_accounts("openai")
        self.assertEqual([r.account_label for r in refs], ["primary", "work"])

    def test_all_views_groups_accounts_isolates_cache_and_hides_secrets(self):
        rows = {
            "anthropic": [
                self._entry("a1", "hcnogueira", "secret-tok-1", priority=0),
                self._entry("a2", "claude_code", "secret-tok-2", priority=1),
            ],
            "openai-codex": [
                self._entry("o1", "device_code", "secret-tok-o1", priority=0, base_url="https://example.invalid/codex"),
            ],
        }
        calls = []

        def fake_anthropic(*, api_key=None, base_url=None, read_only=False):
            calls.append(("anthropic", api_key, read_only))
            if api_key == "secret-tok-1":
                return api._entry("anthropic", "ok", windows=[api._window("w1", "five_hour", "s", 12.0, time.time() + 3600)])
            return {**api._entry("anthropic", "error", message="HTTP 429"), "retry_after_s": 300}

        def fake_openai(*, api_key=None, base_url=None, read_only=False):
            calls.append(("openai", api_key, read_only))
            return api._entry("openai", "ok", plan="Plus",
                              windows=[api._window("w", "five_hour", "Session", 5.0, time.time() + 3600)])

        api.FETCHERS["anthropic"] = fake_anthropic
        api.FETCHERS["openai"] = fake_openai
        api.FETCHERS["google"] = lambda: api._entry("google", "not_configured")

        with self._patch_pool(rows):
            deadline = time.time() + 5
            while time.time() < deadline:
                result = api.all_views()
                if all(p["status"] != "loading" for p in result["providers"]):
                    break
                time.sleep(0.02)
            else:
                self.fail("timeout waiting for multi-account refresh")

        providers = result["providers"]
        self.assertEqual([(p["id"], p["account_id"], p["account_label"], p["account_count"]) for p in providers], [
            ("anthropic", "a1", "hcnogueira", 2),
            ("anthropic", "a2", "claude_code", 2),
            ("openai", "o1", "device_code", 1),
            ("google", None, None, 1),
        ])
        self.assertEqual(providers[0]["status"], "ok")
        self.assertEqual(providers[1]["status"], "error")
        self.assertIn(("anthropic", "secret-tok-1", True), calls)
        self.assertIn(("anthropic", "secret-tok-2", True), calls)
        self.assertIn(("openai", None, False), calls)
        wire = json.dumps(result)
        for secret in ("secret-tok-1", "secret-tok-2", "secret-tok-o1", "example.invalid"):
            self.assertNotIn(secret, wire)

        # Renaming an account updates the view without re-fetching, and removing prunes the idle slot.
        rows["anthropic"] = [self._entry("a1", "renamed", "secret-tok-1", priority=0)]
        with self._patch_pool(rows):
            after = api.provider_views("anthropic")
        self.assertEqual(len(after), 1)
        self.assertEqual((after[0]["account_label"], after[0]["account_count"]), ("renamed", 1))
        self.assertNotIn((api._current_home(), "anthropic", "a2"), api._SLOTS)


class SecretScope(unittest.TestCase):
    """Multiplexed gateway: the background thread must install the profile scope itself."""

    def _run(self, multiplex, scope_installed):
        from unittest import mock

        import agent.secret_scope as ss

        with mock.patch.object(ss, "is_multiplex_active", return_value=multiplex), \
                mock.patch.object(ss, "current_secret_scope", return_value={} if scope_installed else None), \
                mock.patch.object(ss, "build_profile_secret_scope", return_value={"K": "v"}) as build, \
                mock.patch.object(ss, "set_secret_scope", return_value=mock.Mock()) as set_scope, \
                mock.patch.object(ss, "reset_secret_scope") as reset:
            with api._secret_scope("/tmp/home"):
                pass
        return build, set_scope, reset

    def test_enters_and_resets_scope_when_multiplexed(self):
        build, set_scope, reset = self._run(multiplex=True, scope_installed=False)
        build.assert_called_once()
        set_scope.assert_called_once()
        reset.assert_called_once()

    def test_noop_without_multiplex(self):
        build, set_scope, reset = self._run(multiplex=False, scope_installed=False)
        build.assert_not_called()
        set_scope.assert_not_called()
        reset.assert_not_called()

    def test_noop_when_scope_already_installed(self):
        build, set_scope, _ = self._run(multiplex=True, scope_installed=True)
        build.assert_not_called()
        set_scope.assert_not_called()


if __name__ == "__main__":
    unittest.main(verbosity=2)
