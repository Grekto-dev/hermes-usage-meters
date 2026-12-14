"""Backend of usage-meters, mounted at /api/plugins/usage-meters/.

Collects the plan usage limits of three providers and returns one common shape:

* Anthropic and OpenAI (Codex): uses ``agent.account_usage.fetch_account_usage``, the same
  path as ``/usage`` and ``hermes usage``. Credentials are resolved by Hermes itself; this
  module never reads, copies or logs a token or a cookie.
* Google: runs the official CLI in headless mode (``agy -p "/usage" --output-format json``),
  the way Google allows Antigravity to be used from other tools. No internal API, no
  modified binary, no account pooling.

Nothing is persisted to disk. Each provider has an in-memory cache refreshed in the
background (the last value is returned immediately and renewed once its TTL expires).
"""

from __future__ import annotations

import contextvars
import json
import logging
import os
import shutil
import subprocess
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Optional

from fastapi import APIRouter

router = APIRouter()
log = logging.getLogger("usage_meters")

PLUGIN_ID = "usage-meters"

# Anthropic/OpenAI are light HTTP calls; agy starts a whole process (~7 s, ~4 s of CPU),
# so it is queried far less often.
TTL_S = {"anthropic": 90.0, "openai": 90.0, "google": 300.0}
RETRY_TTL_S = 45.0           # after an error / not configured
MIN_FORCE_INTERVAL_S = 15.0  # repeated manual "refresh" does not hit the provider again
AGY_TIMEOUT_S = 45.0

PROVIDER_ORDER = ("anthropic", "openai", "google")
PROVIDER_LABELS = {"anthropic": "Anthropic", "openai": "OpenAI", "google": "Google"}


# ── common shape ─────────────────────────────────────────────────────────────

def _window(
    key: str, kind: str, label: str, used_percent: Optional[float], resets_at: Optional[float],
    *, group: Optional[str] = None, scope: str = "account",
) -> dict[str, Any]:
    used = None if used_percent is None else round(min(100.0, max(0.0, float(used_percent))), 1)
    return {
        "key": key, "kind": kind, "label": label, "group": group, "scope": scope,
        "used_percent": used, "resets_at": resets_at,
    }


def _pick_primary(windows: list[dict[str, Any]]) -> Optional[str]:
    """The window the status-bar ring shows: the most used 5 h one; without it, the most used."""
    usable = [w for w in windows if w["used_percent"] is not None and w["scope"] == "account"]
    if not usable:
        return None
    five = [w for w in usable if w["kind"] == "five_hour"]
    pool = five or usable
    return max(pool, key=lambda w: w["used_percent"])["key"]


def _entry(pid: str, status: str, *, windows: Optional[list[dict[str, Any]]] = None,
           plan: Optional[str] = None, message: Optional[str] = None) -> dict[str, Any]:
    windows = windows or []
    return {
        "id": pid, "label": PROVIDER_LABELS[pid], "status": status, "plan": plan,
        "message": message, "windows": windows, "primary": _pick_primary(windows),
        "fetched_at": time.time(),
    }


def _classify(label: str) -> str:
    low = label.lower()
    if "session" in low or "5h" in low or "5 h" in low or "five" in low:
        return "five_hour"
    if "week" in low:
        return "weekly"
    return "other"


def _epoch(dt: Optional[datetime]) -> Optional[float]:
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def _parse_iso(value: Any) -> Optional[float]:
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    text = text[:-1] + "+00:00" if text.endswith("Z") else text
    try:
        return _epoch(datetime.fromisoformat(text))
    except ValueError:
        return None


# ── Anthropic / OpenAI (through Hermes) ──────────────────────────────────────

def snapshot_to_entry(pid: str, snapshot: Any) -> dict[str, Any]:
    """Convert a Hermes ``AccountUsageSnapshot`` into the plugin's shape."""
    if snapshot.unavailable_reason:
        return _entry(pid, "unavailable", message=str(snapshot.unavailable_reason))
    windows: list[dict[str, Any]] = []
    for index, w in enumerate(snapshot.windows):
        scope = getattr(w, "scope", "account")
        kind = "weekly_model" if scope == "model" else _classify(w.label)
        label = w.label
        if scope == "model":
            # "Opus week" -> "Opus"
            label = label.replace(" week", "").replace(" Week", "").strip() or label
        windows.append(_window(
            f"{pid}:{index}:{kind}", kind, label, w.used_percent, _epoch(w.reset_at), scope=scope,
        ))
    if not windows:
        return _entry(pid, "unavailable", message="no usage windows reported")
    return _entry(pid, "ok", windows=windows, plan=snapshot.plan)


def _not_signed_in_types() -> tuple[type[BaseException], ...]:
    types: list[type[BaseException]] = []
    try:
        from agent.account_usage import NoCodexUsageCredential

        types.append(NoCodexUsageCredential)
    except Exception:
        pass
    try:
        from hermes_cli.auth_constants import AuthError

        types.append(AuthError)
    except Exception:
        pass
    return tuple(types)


def _fetch_via_hermes(pid: str, hermes_slug: str) -> dict[str, Any]:
    try:
        from agent.account_usage import describe_fetch_error, fetch_account_usage
    except Exception:  # a Hermes without this module (older version)
        return _entry(pid, "error", message="this Hermes version has no account usage API")

    errors: list[BaseException] = []
    snapshot = fetch_account_usage(hermes_slug, on_error=errors.append)
    if snapshot is None:
        if not errors:
            return _entry(pid, "not_configured")
        err = errors[0]
        signed_out = _not_signed_in_types()
        if signed_out and isinstance(err, signed_out):
            return _entry(pid, "not_configured")
        return _entry(pid, "error", message=describe_fetch_error(err))
    return snapshot_to_entry(pid, snapshot)


def _fetch_anthropic() -> dict[str, Any]:
    return _fetch_via_hermes("anthropic", "anthropic")


def _fetch_openai() -> dict[str, Any]:
    return _fetch_via_hermes("openai", "openai-codex")


# ── Google (agy, headless) ───────────────────────────────────────────────────

def _find_agy() -> Optional[str]:
    found = shutil.which("agy")
    if found:
        return found
    fallback = Path.home() / ".local" / "bin" / "agy"
    return str(fallback) if fallback.is_file() and os.access(fallback, os.X_OK) else None


def _data_dir() -> Path:
    try:
        from hermes_constants import get_hermes_home

        base = Path(get_hermes_home())
    except Exception:
        base = Path.home() / ".hermes"
    path = base / "plugin-data" / PLUGIN_ID
    path.mkdir(parents=True, exist_ok=True)
    return path


def _short_group(name: str) -> str:
    cleaned = name.strip()
    low = cleaned.lower()
    if low.startswith("claude and gpt"):
        return "Claude & GPT"
    for suffix in (" models", " model"):
        if low.endswith(suffix):
            cleaned = cleaned[: -len(suffix)]
            break
    return cleaned.strip() or name


def _agy_window_kind(window: str, name: str) -> str:
    low = f"{window} {name}".lower()
    if "5h" in low or "five" in low or "5 h" in low:
        return "five_hour"
    if "week" in low:
        return "weekly"
    return "other"


def parse_agy_usage(stdout: str) -> Optional[list[dict[str, Any]]]:
    """Parse the output of ``agy -p "/usage" --output-format json``. ``None`` = unknown format."""
    payload: Optional[dict[str, Any]] = None
    for line in reversed([ln for ln in stdout.splitlines() if ln.strip().startswith("{")]):
        try:
            candidate = json.loads(line)
        except ValueError:
            continue
        if isinstance(candidate, dict):
            payload = candidate
            break
    if payload is None:
        return None

    windows: list[dict[str, Any]] = []
    groups = (((payload.get("command") or {}).get("data") or {}).get("groups"))
    if isinstance(groups, list):
        for group in groups:
            gname = _short_group(str(group.get("name", "")))
            for bucket in group.get("buckets") or []:
                remaining = bucket.get("remaining_fraction")
                if not isinstance(remaining, (int, float)):
                    continue
                kind = _agy_window_kind(str(bucket.get("window", "")), str(bucket.get("name", "")))
                windows.append(_window(
                    f"google:{gname}:{bucket.get('id') or kind}", kind, gname,
                    (1.0 - float(remaining)) * 100.0, _parse_iso(bucket.get("reset_time")), group=gname,
                ))
        return windows or None

    # Fallback: the TSV text (group \t window \t NN% \t reset).
    response = payload.get("response")
    if isinstance(response, str):
        for line in response.splitlines():
            parts = line.split("\t")
            if len(parts) < 3 or not parts[2].strip().endswith("%"):
                continue
            try:
                remaining = float(parts[2].strip().rstrip("%")) / 100.0
            except ValueError:
                continue
            gname = _short_group(parts[0])
            kind = _agy_window_kind("", parts[1])
            windows.append(_window(
                f"google:{gname}:{kind}", kind, gname, (1.0 - remaining) * 100.0,
                _parse_iso(parts[3] if len(parts) > 3 else None), group=gname,
            ))
    return windows or None


def _fetch_google() -> dict[str, Any]:
    agy = _find_agy()
    if not agy:
        return _entry("google", "not_configured", message="agy not installed")
    try:
        done = subprocess.run(
            [agy, "-p", "/usage", "--output-format", "json"],
            cwd=_data_dir(), stdin=subprocess.DEVNULL, capture_output=True, text=True,
            timeout=AGY_TIMEOUT_S, check=False,
        )
    except subprocess.TimeoutExpired:
        return _entry("google", "error", message="agy timed out")
    except OSError as exc:
        return _entry("google", "error", message=type(exc).__name__)

    windows = parse_agy_usage(done.stdout or "")
    if windows:
        return _entry("google", "ok", windows=windows)
    blob = f"{done.stdout}\n{done.stderr}".lower()
    if any(word in blob for word in ("log in", "login", "sign in", "unauthenticated", "not authenticated")):
        return _entry("google", "not_configured", message="agy is not signed in")
    return _entry("google", "error", message=f"agy exited {done.returncode} without usage data")


FETCHERS: dict[str, Callable[[], dict[str, Any]]] = {
    "anthropic": _fetch_anthropic,
    "openai": _fetch_openai,
    "google": _fetch_google,
}


# ── cache with background refresh ────────────────────────────────────────────

class _Slot:
    def __init__(self) -> None:
        self.data: Optional[dict[str, Any]] = None
        self.refreshing = False
        self.lock = threading.Lock()


# One slot per (Hermes home, provider): different profiles may use different accounts.
_SLOTS: dict[tuple[str, str], _Slot] = {}
_SLOTS_LOCK = threading.Lock()


def _current_home() -> str:
    try:
        from hermes_constants import get_hermes_home

        return str(get_hermes_home())
    except Exception:
        return str(Path.home() / ".hermes")


def _slot(home: str, pid: str) -> _Slot:
    with _SLOTS_LOCK:
        return _SLOTS.setdefault((home, pid), _Slot())


@contextmanager
def _secret_scope(home: str):
    """Install the profile's credential scope when the gateway is multiplexed.

    On a multiplexed gateway, resolving a credential outside a scope raises
    ``UnscopedSecretError``, and a background thread does not inherit the request's scope.
    Uses only the public ``agent.secret_scope`` API. Does nothing without multiplexing or
    when a scope is already installed.
    """
    token = None
    try:
        from agent.secret_scope import (
            build_profile_secret_scope, current_secret_scope, is_multiplex_active, set_secret_scope,
        )

        if is_multiplex_active() and current_secret_scope() is None:
            secrets = build_profile_secret_scope(Path(home))
            token = set_secret_scope(secrets, profile_home=home)
    except Exception as exc:
        log.warning("profile secret scope unavailable: %s", type(exc).__name__)
    try:
        yield
    finally:
        if token is not None:
            try:
                from agent.secret_scope import reset_secret_scope

                reset_secret_scope(token)
            except Exception as exc:
                log.warning("profile secret scope reset failed: %s", type(exc).__name__)


def _ttl(pid: str, data: dict[str, Any]) -> float:
    return TTL_S[pid] if data["status"] == "ok" else RETRY_TTL_S


def _refresh(home: str, pid: str) -> None:
    slot = _slot(home, pid)
    try:
        with _secret_scope(home):
            result = FETCHERS[pid]()
    except Exception as exc:  # fail-open: never takes the gateway down
        log.warning("usage fetch failed for %s: %s", pid, type(exc).__name__)
        result = _entry(pid, "error", message=type(exc).__name__)
    with slot.lock:
        # A transient failure does not erase the last good value (it is marked stale).
        if result["status"] == "error" and slot.data and slot.data["status"] == "ok":
            slot.data = {**slot.data, "stale": True, "message": result["message"]}
            slot.data["checked_at"] = time.time()
        else:
            result["checked_at"] = result["fetched_at"]
            slot.data = result
        slot.refreshing = False


def _kick(home: str, pid: str) -> None:
    slot = _slot(home, pid)
    with slot.lock:
        if slot.refreshing:
            return
        slot.refreshing = True
    # copy_context: carries the request's profile/credential scope into the thread.
    ctx = contextvars.copy_context()
    threading.Thread(
        target=ctx.run, args=(_refresh, home, pid), name=f"usage-meters-{pid}", daemon=True,
    ).start()


def provider_view(pid: str, *, force: bool = False, home: Optional[str] = None) -> dict[str, Any]:
    home = home or _current_home()
    slot = _slot(home, pid)
    with slot.lock:
        data = slot.data
        refreshing = slot.refreshing
    now = time.time()
    if data is None:
        if not refreshing:
            _kick(home, pid)
        return {"id": pid, "label": PROVIDER_LABELS[pid], "status": "loading", "plan": None,
                "message": None, "windows": [], "primary": None, "fetched_at": None}
    age = now - data.get("checked_at", data["fetched_at"])
    if (force and age >= MIN_FORCE_INTERVAL_S) or age >= _ttl(pid, data):
        _kick(home, pid)
    return {**data, "refreshing": refreshing}


def all_views(*, force: bool = False) -> dict[str, Any]:
    home = _current_home()
    return {"providers": [provider_view(pid, force=force, home=home) for pid in PROVIDER_ORDER],
            "server_time": time.time()}


@router.get("/usage")
def get_usage() -> dict[str, Any]:
    return all_views()


@router.post("/refresh")
def post_refresh() -> dict[str, Any]:
    return all_views(force=True)
