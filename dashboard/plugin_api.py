"""Backend of usage-meters, mounted at /api/plugins/usage-meters/.

Collects the plan usage limits of three providers and returns one common shape:

* Anthropic and OpenAI (Codex): uses ``agent.account_usage.fetch_account_usage``, the same
  path as ``/usage`` and ``hermes usage``. Credentials are resolved and the request is made
  by Hermes itself; this module never stores or logs a token or a cookie.
  For Anthropic the response body is parsed here (see ``parse_anthropic_usage``): Hermes
  scales ``utilization <= 1`` by 100, which turns 1 % used into 100 %.
* Google: runs the official CLI in headless mode (``agy -p "/usage" --output-format json``),
  the way Google allows Antigravity to be used from other tools. No internal API, no
  modified binary, no account pooling.

Rule for every provider: a failed or unreadable query is never shown as usage. What cannot
be read is ``None`` ("—" in the UI), not 0 and not 100.

Nothing is persisted to disk. Each provider has an in-memory cache refreshed in the
background (the last value is returned immediately and renewed once its TTL expires).
"""

from __future__ import annotations

import base64
import contextvars
import hashlib
import json
import logging
import math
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
# Anthropic's usage endpoint answers 429 readily, and it is shared with every other client
# of the same account.
TTL_S = {"anthropic": 180.0, "openai": 90.0, "google": 300.0}
RETRY_TTL_S = 45.0           # after an error / not configured
MIN_FORCE_INTERVAL_S = 15.0  # repeated manual "refresh" does not hit the provider again
AGY_TIMEOUT_S = 45.0
DEFAULT_BACKOFF_S = 300.0    # rate limited without a usable Retry-After
MIN_BACKOFF_S = 120.0
MAX_BACKOFF_S = 3600.0
CREDENTIAL_GRACE_S = 1800.0  # a credential that vanishes briefly does not remove the meter
OVERAGE_CEILING = 105.0      # above this a "percentage" is not a percentage

PROVIDER_ORDER = ("anthropic", "openai", "google")
PROVIDER_LABELS = {"anthropic": "Anthropic", "openai": "OpenAI", "google": "Google"}
HERMES_SLUGS = {"anthropic": "anthropic", "openai": "openai-codex"}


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
    """The window the status-bar ring shows: the most used 5 h one; without it, the most used.

    An unreadable 5 h window stays primary (the ring shows "—") rather than being silently
    replaced by the weekly figure.
    """
    account = [w for w in windows if w["scope"] == "account"]
    five = [w for w in account if w["kind"] == "five_hour"]
    known = [w for w in (five or account) if w["used_percent"] is not None]
    if known:
        return max(known, key=lambda w: w["used_percent"])["key"]
    return five[0]["key"] if five else None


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
        reason = str(snapshot.unavailable_reason)
        # Hermes reports HTTP 429 as "unavailable"; it is a passing failure, not a missing plan.
        if reason.startswith("Rate limited"):
            return {**_entry(pid, "error", message=reason), "retry_after_s": DEFAULT_BACKOFF_S}
        return _entry(pid, "unavailable", message=reason)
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


def _from_hermes(pid: str, snapshot: Any, errors: list[BaseException]) -> dict[str, Any]:
    """Entry for whatever ``fetch_account_usage`` returned (snapshot or nothing)."""
    from agent.account_usage import describe_fetch_error

    if snapshot is None:
        if not errors:
            return _entry(pid, "not_configured")
        err = errors[0]
        signed_out = _not_signed_in_types()
        if signed_out and isinstance(err, signed_out):
            return _entry(pid, "not_configured")
        return _entry(pid, "error", message=describe_fetch_error(err))
    return snapshot_to_entry(pid, snapshot)


def _fetch_via_hermes(
    pid: str, hermes_slug: str, *,
    api_key: Optional[str] = None, base_url: Optional[str] = None, read_only: bool = False,
) -> dict[str, Any]:
    try:
        from agent.account_usage import fetch_account_usage
    except Exception:  # a Hermes without this module (older version)
        return _entry(pid, "error", message="this Hermes version has no account usage API")

    errors: list[BaseException] = []
    kwargs: dict[str, Any] = {"on_error": errors.append}
    if api_key:
        kwargs["api_key"] = api_key
        kwargs["read_only"] = read_only
    if base_url:
        kwargs["base_url"] = base_url
    return _from_hermes(pid, fetch_account_usage(hermes_slug, **kwargs), errors)


# ── Anthropic ────────────────────────────────────────────────────────────────
#
# ``GET api/oauth/usage`` reports percentages on a 0-100 scale: ``utilization: 1.0`` is 1 %.
# Never guess the scale from the size of a number.

_ANTHROPIC_FLAT = (
    ("five_hour", "five_hour", ""),
    ("seven_day", "weekly", ""),
    ("seven_day_opus", "weekly_model", "Opus"),
    ("seven_day_sonnet", "weekly_model", "Sonnet"),
)
_ANTHROPIC_LABELS = {"five_hour": "Current session", "weekly": "Current week"}


def _percent(value: Any) -> Optional[float]:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return None
    if value < 0 or value > OVERAGE_CEILING:
        return None
    return min(100.0, float(value))


def _limit_slot(item: dict[str, Any]) -> Optional[tuple[str, str]]:
    kind = item.get("kind")
    if kind == "session":
        return "five_hour", ""
    if kind == "weekly_all":
        return "weekly", ""
    if kind == "weekly_scoped":
        scope = item.get("scope") or {}
        name = (scope.get("model") or {}).get("display_name") or scope.get("surface")
        return ("weekly_model", str(name)) if name else None
    return None


def parse_anthropic_usage(payload: Any) -> list[dict[str, Any]]:
    """Windows from the usage response: ``limits[]`` plus the older flat fields.

    Both describe the same windows. When they disagree, or a value is not a percentage, the
    window is reported as unknown.
    """
    if not isinstance(payload, dict):
        return []
    seen: dict[tuple[str, str], tuple[list[Any], list[float]]] = {}

    def add(slot: tuple[str, str], used: Any, resets_at: Any) -> None:
        if used is None:
            return
        values, resets = seen.setdefault(slot, ([], []))
        values.append(used)
        when = _parse_iso(resets_at)
        if when is not None:
            resets.append(when)

    limits = payload.get("limits")
    for item in limits if isinstance(limits, list) else []:
        if isinstance(item, dict) and (slot := _limit_slot(item)):
            add(slot, item.get("percent"), item.get("resets_at"))
    for field, kind, name in _ANTHROPIC_FLAT:
        flat = payload.get(field)
        if isinstance(flat, dict):
            add((kind, name), flat.get("utilization"), flat.get("resets_at"))

    windows = []
    for (kind, name), (values, resets) in seen.items():
        readings = [_percent(v) for v in values]
        known = [r for r in readings if r is not None]
        consistent = len(known) == len(readings) and max(known) - min(known) <= 2.0
        windows.append(_window(
            f"anthropic:{kind}:{name}", kind, _ANTHROPIC_LABELS.get(kind, name),
            known[0] if consistent else None, resets[0] if resets else None,
            scope="model" if kind == "weekly_model" else "account",
        ))
    return windows


def anthropic_fallback_entry(snapshot: Any) -> dict[str, Any]:
    """Used only if Hermes stops handing over the response: its 100 may really be 1."""
    entry = snapshot_to_entry("anthropic", snapshot)
    for window in entry["windows"]:
        if window["used_percent"] == 100.0:
            window["used_percent"] = None
    entry["primary"] = _pick_primary(entry["windows"])
    return entry


def _retry_after(headers: Any) -> float:
    try:
        seconds = float(headers.get("retry-after"))
    except (TypeError, ValueError):
        return DEFAULT_BACKOFF_S
    return seconds if seconds > 0 else DEFAULT_BACKOFF_S


def _fetch_anthropic(
    *, api_key: Optional[str] = None, base_url: Optional[str] = None, read_only: bool = False,
) -> dict[str, Any]:
    """Hermes resolves, refreshes and calls; the plugin only keeps the response body.

    ``_UsageAttempt`` is the per-fetch object Hermes passes the response through. It is a
    private hook, so its absence falls back to the normalized snapshot.
    """
    try:
        import httpx
        from agent.account_usage import _UsageAttempt, fetch_account_usage
    except Exception:
        entry = _fetch_via_hermes("anthropic", "anthropic", api_key=api_key, base_url=base_url, read_only=read_only)
        for window in entry["windows"]:
            if window["used_percent"] == 100.0:
                window["used_percent"] = None
        entry["primary"] = _pick_primary(entry["windows"])
        return entry

    class KeepResponse(_UsageAttempt):
        payload: Any = None
        retry_after_s: Optional[float] = None

        def anthropic_payload(self, token: str) -> dict:
            try:
                self.payload = super().anthropic_payload(token)
            except httpx.HTTPStatusError as exc:
                if exc.response.status_code == 429:
                    self.retry_after_s = _retry_after(exc.response.headers)
                raise
            return self.payload

    attempt = KeepResponse()
    errors: list[BaseException] = []
    kwargs: dict[str, Any] = {"on_error": errors.append, "_attempt": attempt}
    if api_key:
        kwargs["api_key"] = api_key
        kwargs["read_only"] = read_only
    if base_url:
        kwargs["base_url"] = base_url
    snapshot = fetch_account_usage("anthropic", **kwargs)

    if attempt.payload is not None:
        windows = parse_anthropic_usage(attempt.payload)
        if not windows:
            return _entry("anthropic", "error", message="unrecognised usage response")
        return _entry("anthropic", "ok", windows=windows)
    if snapshot is not None and snapshot.windows:
        return anthropic_fallback_entry(snapshot)
    entry = _from_hermes("anthropic", snapshot, errors)
    if attempt.retry_after_s is not None:
        entry["retry_after_s"] = attempt.retry_after_s
    return entry


def _fetch_openai(
    *, api_key: Optional[str] = None, base_url: Optional[str] = None, read_only: bool = False,
) -> dict[str, Any]:
    return _fetch_via_hermes("openai", "openai-codex", api_key=api_key, base_url=base_url, read_only=read_only)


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
                if isinstance(remaining, bool) or not isinstance(remaining, (int, float)):
                    continue
                kind = _agy_window_kind(str(bucket.get("window", "")), str(bucket.get("name", "")))
                used = (1.0 - float(remaining)) * 100.0 if 0.0 <= remaining <= 1.0 else None
                windows.append(_window(
                    f"google:{gname}:{bucket.get('id') or kind}", kind, gname,
                    used, _parse_iso(bucket.get("reset_time")), group=gname,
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


# ── account discovery ────────────────────────────────────────────────────────

class _AccountRef:
    __slots__ = ("provider", "account_id", "account_label", "api_key", "base_url", "explicit")

    def __init__(
        self,
        provider: str,
        account_id: Optional[str],
        account_label: Optional[str],
        api_key: Optional[str] = None,
        base_url: Optional[str] = None,
        explicit: bool = False,
    ) -> None:
        self.provider = provider
        self.account_id = account_id
        self.account_label = account_label
        self.api_key = api_key
        self.base_url = base_url
        self.explicit = explicit

    @property
    def slot_key(self) -> str:
        return self.account_id or ""


def _codex_principal_key(token: str) -> Optional[str]:
    """Non-secret ``(chatgpt_account_id, user/sub)`` decoded from a Codex JWT payload.

    Used only to avoid counting two logins of the same workspace member as two meters;
    never verifies signatures and never stores or logs the token.
    """
    parts = token.split(".")
    if len(parts) < 2:
        return None
    try:
        padded = parts[1] + "=" * (-len(parts[1]) % 4)
        claims = json.loads(base64.urlsafe_b64decode(padded.encode("ascii")))
    except Exception:
        return None
    if not isinstance(claims, dict):
        return None
    auth_claims = claims.get("https://api.openai.com/auth")
    if not isinstance(auth_claims, dict):
        return None
    account_id = auth_claims.get("chatgpt_account_id")
    user_id = auth_claims.get("chatgpt_user_id")
    subject = user_id if isinstance(user_id, str) and user_id.strip() else claims.get("sub")
    if not (isinstance(account_id, str) and account_id.strip() and isinstance(subject, str) and subject.strip()):
        return None
    return f"codex:{account_id.strip()}:{subject.strip()}"


def _dedupe_key(pid: str, token: str) -> str:
    if pid == "openai":
        if principal := _codex_principal_key(token):
            return principal
    return f"fp:{hashlib.sha256(token.encode('utf-8')).hexdigest()}"


def discover_accounts(pid: str, home: Optional[str] = None) -> list[_AccountRef]:
    """List the accounts to meter for *pid*, in Hermes priority order.

    Google stays single-account (Antigravity forbids account pooling). Anthropic and OpenAI
    read the profile's credential pool via the public ``agent.credential_pool`` API. Only
    live OAuth credentials are eligible for plan-usage meters.
    """
    slug = HERMES_SLUGS.get(pid)
    if not slug:
        return [_AccountRef(pid, None, None)]
    home = home or _current_home()
    try:
        from agent.credential_pool import AUTH_TYPE_OAUTH, STATUS_DEAD, load_pool

        with _secret_scope(home):
            pool = load_pool(slug)
            entries = pool.entries()
    except Exception as exc:
        log.warning("credential pool unavailable for %s: %s", pid, type(exc).__name__)
        return [_AccountRef(pid, None, None)]

    if not entries:
        return [_AccountRef(pid, None, None)]

    seen: set[str] = set()
    ordered = sorted(enumerate(entries), key=lambda item: (getattr(item[1], "priority", 0), item[0]))
    found: list[tuple[Optional[str], Optional[str], str, Optional[str]]] = []
    for _, entry in ordered:
        if getattr(entry, "auth_type", None) != AUTH_TYPE_OAUTH:
            continue
        if getattr(entry, "last_status", None) == STATUS_DEAD:
            continue
        token = str(getattr(entry, "runtime_api_key", "") or "").strip()
        if not token:
            continue
        key = _dedupe_key(pid, token)
        if key in seen:
            continue
        seen.add(key)
        raw_id = str(getattr(entry, "id", "") or "").strip() or None
        raw_label = str(getattr(entry, "label", "") or "").strip() or raw_id
        raw_base = str(getattr(entry, "runtime_base_url", "") or "").strip() or None
        found.append((raw_id, raw_label, token, raw_base))

    if not found:
        return []
    explicit = len(found) > 1
    return [
        _AccountRef(
            pid,
            account_id=account_id,
            account_label=account_label,
            api_key=token if explicit else None,
            base_url=base_url if explicit else None,
            explicit=explicit,
        )
        for account_id, account_label, token, base_url in found
    ]


# ── cache with background refresh ────────────────────────────────────────────

class _Slot:
    def __init__(self) -> None:
        self.data: Optional[dict[str, Any]] = None
        self.refreshing = False
        self.lock = threading.Lock()


# One slot per (Hermes home, provider, account id): different profiles and accounts are isolated.
_SLOTS: dict[tuple[str, str, str], _Slot] = {}
_SLOTS_LOCK = threading.Lock()


def _current_home() -> str:
    try:
        from hermes_constants import get_hermes_home

        return str(get_hermes_home())
    except Exception:
        return str(Path.home() / ".hermes")


def _slot(home: str, pid: str, account_key: str = "") -> _Slot:
    with _SLOTS_LOCK:
        return _SLOTS.setdefault((home, pid, account_key), _Slot())


def _prune_slots(home: str, pid: str, active_keys: set[str]) -> None:
    with _SLOTS_LOCK:
        stale = [k for k in _SLOTS if k[0] == home and k[1] == pid and k[2] not in active_keys]
        for key in stale:
            if not _SLOTS[key].refreshing:
                del _SLOTS[key]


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
    if data.get("retry_after_s") is not None:
        return min(MAX_BACKOFF_S, max(MIN_BACKOFF_S, data["retry_after_s"]))
    return TTL_S[pid] if data["status"] == "ok" and not data.get("stale") else RETRY_TTL_S


def _expire(data: dict[str, Any], now: float) -> tuple[dict[str, Any], bool]:
    """A figure from a window that has already reset says nothing about the current one."""
    expired = [w for w in data["windows"] if w["resets_at"] is not None and w["resets_at"] <= now]
    if not expired:
        return data, False
    windows = [{**w, "used_percent": None, "resets_at": None} if w in expired else w for w in data["windows"]]
    return {**data, "windows": windows, "primary": _pick_primary(windows)}, True


def _refresh(home: str, pid: str, account: Optional[_AccountRef] = None) -> None:
    account_key = account.slot_key if account is not None else ""
    slot = _slot(home, pid, account_key)
    try:
        with _secret_scope(home):
            if account is not None and account.explicit:
                result = FETCHERS[pid](
                    api_key=account.api_key, base_url=account.base_url, read_only=True,
                )
            else:
                result = FETCHERS[pid]()
    except Exception as exc:  # fail-open: never takes the gateway down
        log.warning("usage fetch failed for %s: %s", pid, type(exc).__name__)
        result = _entry(pid, "error", message=type(exc).__name__)
    with slot.lock:
        # A passing failure does not erase the last good value (it is marked stale).
        now = time.time()
        previous = slot.data if slot.data and slot.data["status"] == "ok" else None
        passing = result["status"] == "error" or (
            previous is not None and result["status"] == "not_configured"
            and now - previous["fetched_at"] < CREDENTIAL_GRACE_S)
        if previous is not None and passing:
            slot.data = {**previous, "stale": True, "message": result["message"],
                         "checked_at": now, "retry_after_s": result.get("retry_after_s")}
        else:
            result["checked_at"] = result["fetched_at"]
            slot.data = result
        slot.refreshing = False


def _kick(home: str, pid: str, account: Optional[_AccountRef] = None) -> None:
    account_key = account.slot_key if account is not None else ""
    slot = _slot(home, pid, account_key)
    with slot.lock:
        if slot.refreshing:
            return
        slot.refreshing = True
    # copy_context: carries the request's profile/credential scope into the thread.
    ctx = contextvars.copy_context()
    name = f"usage-meters-{pid}-{account_key}" if account_key else f"usage-meters-{pid}"
    threading.Thread(
        target=ctx.run, args=(_refresh, home, pid, account), name=name, daemon=True,
    ).start()


def _account_view(
    home: str, pid: str, account: _AccountRef, account_count: int, *, force: bool = False,
) -> dict[str, Any]:
    slot = _slot(home, pid, account.slot_key)
    with slot.lock:
        data = slot.data
        refreshing = slot.refreshing
    now = time.time()
    meta = {
        "account_id": account.account_id,
        "account_label": account.account_label,
        "account_count": account_count,
    }
    if data is None:
        if not refreshing:
            _kick(home, pid, account)
        return {"id": pid, "label": PROVIDER_LABELS[pid], **meta, "status": "loading", "plan": None,
                "message": None, "windows": [], "primary": None, "fetched_at": None}
    age = now - data.get("checked_at", data["fetched_at"])
    view, expired = _expire(data, now)
    early = (force or expired) and data.get("retry_after_s") is None and age >= MIN_FORCE_INTERVAL_S
    if early or age >= _ttl(pid, data):
        _kick(home, pid, account)
    return {**view, **meta, "refreshing": refreshing}


def provider_views(pid: str, *, force: bool = False, home: Optional[str] = None) -> list[dict[str, Any]]:
    home = home or _current_home()
    accounts = discover_accounts(pid, home)
    _prune_slots(home, pid, {a.slot_key for a in accounts})
    count = len(accounts)
    return [_account_view(home, pid, account, count, force=force) for account in accounts]


def provider_view(pid: str, *, force: bool = False, home: Optional[str] = None) -> dict[str, Any]:
    views = provider_views(pid, force=force, home=home)
    if views:
        return views[0]
    return {**_entry(pid, "not_configured"), "account_id": None, "account_label": None, "account_count": 0}


def all_views(*, force: bool = False) -> dict[str, Any]:
    home = _current_home()
    providers: list[dict[str, Any]] = []
    for pid in PROVIDER_ORDER:
        providers.extend(provider_views(pid, force=force, home=home))
    return {"providers": providers, "server_time": time.time()}


@router.get("/usage")
def get_usage() -> dict[str, Any]:
    return all_views()


@router.post("/refresh")
def post_refresh() -> dict[str, Any]:
    return all_views(force=True)
