"""Runs the backend for real (no mocks) with Hermes's Python and prints numbers only.

Usage: python tests/live_backend.py   (needs hermes_bootstrap; uses your real accounts)
"""
import importlib.util
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path.home() / ".hermes" / "hermes-agent"))
import hermes_bootstrap  # noqa: F401,E402

spec = importlib.util.spec_from_file_location(
    "plugin_api", Path(__file__).resolve().parents[1] / "dashboard" / "plugin_api.py")
api = importlib.util.module_from_spec(spec)
spec.loader.exec_module(api)

first = api.all_views()
print("first call:", [(p["id"], p["status"]) for p in first["providers"]])
deadline = time.time() + 60
while time.time() < deadline:
    views = api.all_views()["providers"]
    if all(v["status"] != "loading" for v in views):
        break
    time.sleep(1)
for v in views:
    print(f"== {v['id']} status={v['status']} plan={v['plan']} primary={v['primary']} msg={v['message']}")
    for w in v["windows"]:
        print(f"   {w['kind']:13} {w['label']:14} used={w['used_percent']}% resets_at={w['resets_at']} scope={w['scope']}")
t0 = time.time()
api.all_views()
print("cached call: %.4fs" % (time.time() - t0))
