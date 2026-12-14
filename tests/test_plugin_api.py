"""Backend tests (stdlib unittest, no network).

Run with Hermes's own Python (it ships fastapi/httpx):
    HERMES_HOME=$HOME/.hermes ~/.hermes/tools/python-3.14.9+*/bin/python3 -I tests/test_plugin_api.py
"""
import importlib.util
import json
import sys
import time
import types
import unittest
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path.home() / ".hermes" / "hermes-agent"))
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

    def test_unavailable(self):
        entry = api.snapshot_to_entry("anthropic", self._snapshot([], reason="API key"))
        self.assertEqual(entry["status"], "unavailable")

    def test_percent_clamped(self):
        self.assertEqual(api._window("k", "weekly", "x", 140.0, None)["used_percent"], 100.0)
        self.assertEqual(api._window("k", "weekly", "x", -3.0, None)["used_percent"], 0.0)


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
