#!/usr/bin/env python3
"""
claude-token-display — minimal HTTP/SSE bridge between claude-tokens and a
browser-based status window.

Architecture:
  - spawns `claude-tokens --all --follow --watch-new --require-open --wait
    --max-age 999999 --json` as a child process
  - reads its NDJSON stdout line by line
  - exposes:
        GET /                  → index.html
        GET /static/<file>     → app.js, app.css, …
        GET /events            → Server-Sent Events stream of session snapshots
        GET /plan              → normalized account rate-limit state (opt-in)
        GET /chats             → chats.html (recent-chats window)
        GET /chats-data        → recent chats across all projects (JSON)
        GET /chat-detail       → the last N text lines of one session (?lines=N)
        GET/POST /settings     → plan-widget + chats settings
        POST /open-dir         → opens a directory in the system file manager
        POST /focus-terminal   → tries to focus the terminal/IDE window for a cwd
        POST /copy             → copy text to the clipboard
        POST /sticky           → pin a monitor window to all workspaces
        POST /chat-delete      → delete one session file (inactive sessions only)
        POST /chat-favorite    → pin/unpin one chat (⭐) in the settings
        POST /chat-rename      → set/clear a custom display name for one chat
        POST /chat-search      → full-text search through the listed chats
        POST /handover         → paste the rollover prompt into the session's
                                 terminal (falls back to clipboard copy)
        GET /handover-status   → HANDOVER.md/session mtimes for the ↻ watcher
        POST /session-exit     → type /exit into the session's terminal

Standard library only; no pip install needed.
"""

import http.server
import json
import os
import queue
import re
import shlex
import shutil
import socketserver
import subprocess
import sys
import threading
import time
from datetime import datetime
from pathlib import Path
from urllib.parse import parse_qs, urlparse

HERE = Path(__file__).resolve().parent
DEFAULT_PORT = 8766
SSE_HEARTBEAT_SEC = 10

# Plan-widget settings live in a small XDG config file. The widget is opt-in
# because it reads the OAuth token from ~/.claude/.credentials.json and makes
# outbound HTTPS calls to api.anthropic.com.
CONFIG_DIR = Path(
    os.environ.get("XDG_CONFIG_HOME") or (Path.home() / ".config")
) / "claude-token-monitor"
CONFIG_PATH = CONFIG_DIR / "config.json"

DEFAULT_SETTINGS = {
    "plan_widget": {
        "enabled": False,
        # One-shot ack: stays True once the user accepted the consent modal.
        # Deliberately not reset when the widget is toggled off, so the dialog
        # only appears once per config file (delete the file to resurface it).
        "consent_acknowledged": False,
        "rows": {
            "main":    True,
            "credits": False,
            # Per-feature buckets (seven_day_opus, …) are discovered at runtime
            # and added here with a default of False.
        },
    },
    # Limits for the recent-chats window (🕘). Both apply combined: first the
    # N newest chats per project directory, then the M newest of those overall.
    # active_first: sort chats of currently running sessions (and, when
    # sorting by directory, their whole directory) above the rest.
    # show_workers: also list subagent ("worker") transcripts
    # (<session>/subagents/agent-*.jsonl) among the recent chats.
    # favorites: pinned session ids (⭐). Favorites are always listed — they
    # neither count against nor compete for the per_dir/total slots, no matter
    # how old they are. only_favorites: show nothing but favorites.
    # only_hits: while a 🔍 search is active, list only the matching chats
    # instead of dimming the others (no effect without a search).
    # detail_lines: how many text lines of the chat's end the expanded
    # conversation shows ("Letzte Zeilen").
    # names: user-given display names (sid → name) shown in the topic column
    # instead of the auto title; the auto title moves into the tooltip.
    "chats": {
        "per_dir": 3,
        "total": 10,
        "active_first": False,
        "show_workers": False,
        "favorites": [],
        "only_favorites": False,
        "only_hits": True,
        "detail_lines": 50,
        "names": {},
    },
    # Window behavior. sticky: show the monitor and its sub-windows (help,
    # recent chats) on all workspaces. Applied via wmctrl when a page loads;
    # set to false to keep windows on the workspace they were opened on.
    "windows": {
        "sticky": True,
    },
    # Main-window card order: usage (most-compacted/fullest first),
    # dir (by project path), start (by session start time, oldest first).
    "display": {
        "sort": "usage",
    },
    # Context-limit watch. notify: desktop message (notify-send) when the
    # context window or the auto-compact point of a model changes.
    # rollover_percent: the user's own "start a new chat" mark in percent of
    # the full context window; 0 = none. Sessions that compact before reaching
    # it are flagged on the card and reported once.
    "limits": {
        "notify": True,
        "rollover_percent": 0,
    },
}

DISPLAY_SORT_MODES = ("usage", "dir", "start")

CHATS_PER_DIR_MAX = 20
CHATS_TOTAL_MAX = 100
CHAT_DETAIL_LINES_MAX = 1000
CHATS_FAVORITES_MAX = 200  # hard cap so the config file cannot grow unbounded
CHATS_NAMES_MAX = 200      # same rationale for custom chat names
CHATS_NAME_MAX_CHARS = 120

# Human labels for the account's rate-limit buckets. Anthropic uses internal
# codenames for some of them; unknown keys get a prettified fallback.
BUCKET_LABELS = {
    "seven_day_opus":        "Opus · 7 Tage",
    "seven_day_sonnet":      "Sonnet · 7 Tage",
    "seven_day_cowork":      "Cowork · 7 Tage",
    "seven_day_oauth_apps":  "OAuth-Apps · 7 Tage",
    "seven_day_omelette":    "Omelette · 7 Tage",
    "omelette_promotional":  "Omelette (Aktion)",
    "tangelo":               "Tangelo",
    "iguana_necktie":        "Iguana",
    "cinder_cove":           "Cinder Cove",
}

# Keys that are handled explicitly, not as generic buckets.
_MAIN_KEYS = {"five_hour", "seven_day", "extra_usage"}

# Cache for the upstream /plan response. The numbers only change when the user
# actually makes a Claude request; refreshing more than once a minute just burns
# the rate-limit budget of our own call.
PLAN_CACHE_TTL_SEC = 60
_plan_cache_lock = threading.Lock()
_plan_cache: dict | None = None
_plan_cache_ts: float = 0.0
_plan_cache_exit: int = 0


def _claude_home() -> Path:
    return Path(os.environ.get("CLAUDE_HOME") or (Path.home() / ".claude"))


def _clamp_int(value, lo: int, hi: int, default: int) -> int:
    """Coerce value to an int within [lo, hi]; fall back to default."""
    try:
        n = int(value)
    except (TypeError, ValueError):
        return default
    return max(lo, min(hi, n))


def _load_settings() -> dict:
    """Read settings from disk, merge over defaults, tolerate corruption."""
    try:
        data = json.loads(CONFIG_PATH.read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        return json.loads(json.dumps(DEFAULT_SETTINGS))  # deep copy
    merged = json.loads(json.dumps(DEFAULT_SETTINGS))
    pw_in = (data.get("plan_widget") or {})
    pw_out = merged["plan_widget"]
    if isinstance(pw_in.get("enabled"), bool):
        pw_out["enabled"] = pw_in["enabled"]
    if isinstance(pw_in.get("consent_acknowledged"), bool):
        pw_out["consent_acknowledged"] = pw_in["consent_acknowledged"]
    rows_in = pw_in.get("rows") or {}
    if isinstance(rows_in, dict):
        for k, v in rows_in.items():
            if isinstance(v, bool):
                pw_out["rows"][k] = v
    ch_in = data.get("chats") or {}
    ch_out = merged["chats"]
    if isinstance(ch_in, dict):
        ch_out["per_dir"] = _clamp_int(
            ch_in.get("per_dir"), 1, CHATS_PER_DIR_MAX, ch_out["per_dir"])
        ch_out["total"] = _clamp_int(
            ch_in.get("total"), 1, CHATS_TOTAL_MAX, ch_out["total"])
        ch_out["detail_lines"] = _clamp_int(
            ch_in.get("detail_lines"), 1, CHAT_DETAIL_LINES_MAX, ch_out["detail_lines"])
        if isinstance(ch_in.get("active_first"), bool):
            ch_out["active_first"] = ch_in["active_first"]
        if isinstance(ch_in.get("show_workers"), bool):
            ch_out["show_workers"] = ch_in["show_workers"]
        if isinstance(ch_in.get("only_favorites"), bool):
            ch_out["only_favorites"] = ch_in["only_favorites"]
        if isinstance(ch_in.get("only_hits"), bool):
            ch_out["only_hits"] = ch_in["only_hits"]
        fav_in = ch_in.get("favorites")
        if isinstance(fav_in, list):
            ch_out["favorites"] = [
                sid for sid in fav_in
                if isinstance(sid, str) and _SID_RE.fullmatch(sid)
            ][:CHATS_FAVORITES_MAX]
        names_in = ch_in.get("names")
        if isinstance(names_in, dict):
            ch_out["names"] = {
                sid: name.strip()[:CHATS_NAME_MAX_CHARS]
                for sid, name in list(names_in.items())[:CHATS_NAMES_MAX]
                if isinstance(sid, str) and _SID_RE.fullmatch(sid)
                and isinstance(name, str) and name.strip()
            }
    win_in = data.get("windows") or {}
    if isinstance(win_in, dict) and isinstance(win_in.get("sticky"), bool):
        merged["windows"]["sticky"] = win_in["sticky"]
    disp_in = data.get("display") or {}
    if isinstance(disp_in, dict) and disp_in.get("sort") in DISPLAY_SORT_MODES:
        merged["display"]["sort"] = disp_in["sort"]
    _merge_limits(data.get("limits"), merged["limits"])
    return merged


def _merge_limits(src, dst: dict) -> None:
    """Copy valid context-limit settings from src over dst."""
    if not isinstance(src, dict):
        return
    if isinstance(src.get("notify"), bool):
        dst["notify"] = src["notify"]
    if "rollover_percent" in src:
        dst["rollover_percent"] = _clamp_int(
            src["rollover_percent"], 0, 99, dst["rollover_percent"])


def _save_settings(data: dict) -> None:
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    tmp = CONFIG_PATH.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, indent=2))
    tmp.replace(CONFIG_PATH)  # atomic on POSIX


# --- plan normalization ---------------------------------------------------

def _parse_reset(iso: str | None) -> int | None:
    """ISO-8601 (e.g. '2026-06-11T11:19:59.851048+00:00') → unix seconds."""
    if not iso:
        return None
    try:
        return int(datetime.fromisoformat(iso).timestamp())
    except (ValueError, TypeError):
        return None


def _plan_type_label() -> str | None:
    """Read the subscription type from the credentials file for a plan label."""
    try:
        raw = json.loads((_claude_home() / ".credentials.json").read_text())
        sub = (raw.get("claudeAiOauth") or {}).get("subscriptionType")
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return None
    if not isinstance(sub, str) or not sub:
        return None
    return {"pro": "Pro", "max": "Max", "free": "Free"}.get(sub.lower(), sub.title())


def _normalize_plan(raw: dict) -> dict:
    """Convert the api.anthropic.com/api/oauth/usage response into a stable
    shape the UI consumes: a main window pair (5h/7d), a list of non-null
    per-feature buckets, and the extra-usage credit balance.
    """
    def window(node: dict | None, seconds: int) -> dict | None:
        if not isinstance(node, dict):
            return None
        return {
            "used_percent": node.get("utilization") or 0,
            "reset_at": _parse_reset(node.get("resets_at")),
            "window_seconds": seconds,
        }

    # Newer responses (e.g. Max) carry a structured `limits` array which is the
    # canonical source; the legacy top-level `five_hour`/`seven_day` objects can
    # be null there. Prefer `limits`, fall back to the legacy fields.
    def from_limits(kind: str, seconds: int) -> dict | None:
        limits = raw.get("limits")
        if not isinstance(limits, list):
            return None
        for entry in limits:
            if isinstance(entry, dict) and entry.get("kind") == kind:
                return {
                    "used_percent": entry.get("percent") or 0,
                    "reset_at": _parse_reset(entry.get("resets_at")),
                    "window_seconds": seconds,
                }
        return None

    out: dict = {
        "plan_type": _plan_type_label(),
        "main": {
            "five_hour": from_limits("session", 18000) or window(raw.get("five_hour"), 18000),
            "seven_day": from_limits("weekly_all", 604800) or window(raw.get("seven_day"), 604800),
        },
        "buckets": [],
        "extra_usage": None,
    }

    for key, val in raw.items():
        if key in _MAIN_KEYS or not isinstance(val, dict):
            continue
        if val.get("utilization") is None and val.get("resets_at") is None:
            continue  # null/empty bucket — not applicable to this account
        seconds = 604800 if key.startswith("seven_day") else None
        out["buckets"].append({
            "key": key,
            "label": BUCKET_LABELS.get(key, key.replace("_", " ").title()),
            "used_percent": val.get("utilization") or 0,
            "reset_at": _parse_reset(val.get("resets_at")),
            "window_seconds": seconds,
        })

    # Extra usage (overage charged when plan limits are exceeded, up to a
    # user-set monthly cap). Prefer the structured `spend` object: it gives
    # amounts in *minor* units with an explicit exponent (2000 @ exp 2 = 20.00),
    # which is unambiguous. Fall back to the legacy `extra_usage`, whose
    # `monthly_limit` is also in minor units (scaled by `decimal_places`).
    def money(node: dict | None) -> float | None:
        if not isinstance(node, dict) or node.get("amount_minor") is None:
            return None
        return node["amount_minor"] / (10 ** (node.get("exponent") or 0))

    spend = raw.get("spend")
    eu = raw.get("extra_usage")
    if isinstance(spend, dict) and isinstance(spend.get("limit"), dict):
        out["extra_usage"] = {
            "is_enabled": bool(spend.get("enabled")),
            "limit": money(spend.get("limit")),
            "used": money(spend.get("used")),
            "currency": spend["limit"].get("currency"),
            "disabled_reason": spend.get("disabled_reason"),
        }
    elif isinstance(eu, dict):
        dp = eu.get("decimal_places") or 0
        lim = eu.get("monthly_limit")
        out["extra_usage"] = {
            "is_enabled": bool(eu.get("is_enabled")),
            "limit": (lim / (10 ** dp)) if isinstance(lim, (int, float)) else None,
            "used": eu.get("used_credits"),
            "currency": eu.get("currency"),
            "disabled_reason": eu.get("disabled_reason"),
        }
    return out


def _get_plan_cached(bin_path: str) -> tuple[dict, int]:
    """Return (data, exit_code). `data` is the normalized plan object on success
    or a `{"error","code"}` envelope on failure. Cached for PLAN_CACHE_TTL_SEC.
    """
    global _plan_cache, _plan_cache_ts, _plan_cache_exit
    now = time.time()
    with _plan_cache_lock:
        if _plan_cache is not None and (now - _plan_cache_ts) < PLAN_CACHE_TTL_SEC:
            return _plan_cache, _plan_cache_exit
    try:
        result = subprocess.run(
            [bin_path, "plan"], capture_output=True, text=True, timeout=15
        )
        stdout = result.stdout.strip()
        stderr = (result.stderr or "").strip()
        if not stdout:
            # The plan subcommand always emits JSON. Empty stdout means the
            # binary is too old (no `plan` subcommand) or crashed before
            # printing. Surface stderr so the UI shows the real cause.
            data = {
                "error": stderr[:240] or "binary returned no output",
                "code": "binary_outdated" if "unexpected argument" in stderr else "no_output",
            }
            exit_code = result.returncode or 4
        else:
            try:
                parsed = json.loads(stdout)
            except json.JSONDecodeError:
                parsed = {"error": f"unparseable response: {stdout[:200]}", "code": "bad_response"}
            if parsed.get("error") or parsed.get("code"):
                data = parsed  # CLI error envelope — forward as-is
            else:
                data = _normalize_plan(parsed)
            exit_code = result.returncode
    except FileNotFoundError:
        data = {"error": f"binary not found: {bin_path}", "code": "binary_missing"}
        exit_code = 4
    except subprocess.TimeoutExpired:
        data = {"error": "plan fetch timed out", "code": "timeout"}
        exit_code = 4
    with _plan_cache_lock:
        _plan_cache = data
        _plan_cache_ts = time.time()
        _plan_cache_exit = exit_code
    return data, exit_code


# --- shared state ---------------------------------------------------------

_scope: str | None = None

_state_lock = threading.Lock()
_sessions: dict[str, dict] = {}

_subscribers_lock = threading.Lock()
_subscribers: list[queue.Queue] = []

_path_cache: dict[str, str] = {}

_claude_tokens_bin: str = "claude-tokens"


def _tilde(path: str | None) -> str | None:
    """Home-Verzeichnis im Pfad durch `~` ersetzen (Anzeige-Kurzform)."""
    if not path:
        return path
    home = str(Path.home())
    if path == home:
        return "~"
    if path.startswith(home + "/"):
        return "~" + path[len(home):]
    return path


# --- context limits -------------------------------------------------------
#
# Two different numbers decide when a chat is "full": the model's context
# window (1M for all current models) and Claude Code's auto-compact window,
# which may be much smaller. Since 2.1.354 (Opus 5.6) an unsaved window means
# "auto" = 400k on 1M models, and a window saved with /autocompact for the
# previous model version is NOT carried over — so a model update silently moves
# the compaction from ~967k to ~367k. The session file names neither number;
# we derive the point from Claude Code's settings files and cross-check it
# against the compactions that really happen (_check_observed_compaction).
# Not visible here: --autocompact and environment variables of a single
# process; the observation check covers those.

AUTO_COMPACT_AUTO_WINDOW = 400_000
# Compaction starts this far below the window (documented: 400k → about 367k,
# 1M → about 967k).
AUTO_COMPACT_RESERVE = 33_000
AUTO_COMPACT_MIN_WINDOW = 100_000
# Idle compaction (long pause, from 200k tokens) is a feature of its own and
# says nothing about the limit. It fires shortly before the one-hour prompt
# cache expires.
IDLE_COMPACT_MIN_GAP_SEC = 50 * 60
LIMITS_STATE_PATH = CONFIG_DIR / "limits.json"
MANAGED_SETTINGS_PATH = Path("/etc/claude-code/managed-settings.json")

_json_cache: dict[str, tuple[tuple[int, int], dict]] = {}
_limits_lock = threading.Lock()
_compacts_seen: dict[str, int] = {}


def _read_json_cached(path: Path) -> dict:
    """Parsed JSON object of a small file, {} if missing or broken."""
    try:
        st = path.stat()
        key = (st.st_mtime_ns, st.st_size)
        hit = _json_cache.get(str(path))
        if hit is not None and hit[0] == key:
            return hit[1]
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        data = {}
    _json_cache[str(path)] = (key, data)
    return data


def _canonical_model(model: str) -> str:
    """claude-haiku-4-5-20251001 / claude-opus-4-6[1m] → without the suffix."""
    return re.sub(r"-\d{8}$", "", re.sub(r"\[.*\]$", "", model.strip()))


def _claude_settings_layers(cwd: str | None) -> list[dict]:
    """Claude Code's settings files, highest precedence first."""
    paths = [MANAGED_SETTINGS_PATH]
    if cwd:
        project = Path(cwd) / ".claude"
        paths += [project / "settings.local.json", project / "settings.json"]
    paths.append(_claude_home() / "settings.json")
    return [_read_json_cached(p) for p in paths]


def _saved_compact_window(layer: dict, model: str) -> int | str | None:
    """Auto-compact window one settings file sets for a model: tokens, "auto"
    or None. The per-model entry beats the top-level key of the same file."""
    per_model = layer.get("modelSettings")
    values = []
    if isinstance(per_model, dict):
        for name, entry in per_model.items():
            if _canonical_model(name) == model and isinstance(entry, dict):
                values.append(entry.get("autoCompactWindow"))
    values.append(layer.get("autoCompactWindow"))
    for value in values:
        if value == "auto":
            return value
        if isinstance(value, int) and not isinstance(value, bool) \
                and value >= AUTO_COMPACT_MIN_WINDOW:
            return value
    return None


def _env_setting(layers: list[dict], name: str) -> str:
    for layer in layers:
        env = layer.get("env")
        if isinstance(env, dict) and name in env:
            return str(env[name]).strip()
    return ""


def _compact_point(model: str, window: int, cwd: str | None) -> tuple[int, str]:
    """(tokens at which Claude Code compacts, source). Source is "saved",
    "auto" or "off"; with "off" the token count is 0."""
    model = _canonical_model(model)
    layers = _claude_settings_layers(cwd)
    enabled = next(
        (la["autoCompactEnabled"] for la in layers
         if isinstance(la.get("autoCompactEnabled"), bool)), True)
    if not enabled or _env_setting(layers, "DISABLE_AUTO_COMPACT").lower() in ("1", "true"):
        return 0, "off"
    from_env = _env_setting(layers, "CLAUDE_CODE_AUTO_COMPACT_WINDOW")
    if from_env.isdigit() and int(from_env) >= AUTO_COMPACT_MIN_WINDOW:
        saved: int | str | None = int(from_env)
    else:
        saved = next(
            (v for v in (_saved_compact_window(la, model) for la in layers)
             if v is not None), None)
    source = "saved" if isinstance(saved, int) else "auto"
    compact_window = saved if isinstance(saved, int) else AUTO_COMPACT_AUTO_WINDOW
    return max(0, min(compact_window, window) - AUTO_COMPACT_RESERVE), source


def _apply_limits(snap: dict, rollover_percent: int) -> bool:
    """Put compact_at / compact_source / compact_before_rollover into the
    snapshot. Returns True if anything changed."""
    model, window = snap.get("model"), snap.get("context_window")
    if not isinstance(model, str) or not isinstance(window, int) or window <= 0:
        return False
    at, source = _compact_point(model, window, snap.get("session_cwd"))
    new = {
        "compact_at": at,
        "compact_source": source,
        "compact_before_rollover": 0 < at < window * rollover_percent / 100,
    }
    changed = any(snap.get(k) != v for k, v in new.items())
    snap.update(new)
    return changed


def _fmt_tokens_de(n: int) -> str:
    return f"{n:,}".replace(",", ".")


def _model_label(model: str) -> str:
    """claude-opus-5-6 → "Opus 5.6"."""
    m = re.fullmatch(r"claude-([a-z]+)-(\d+)(?:-(\d+))?", model)
    if not m:
        return model
    return f"{m[1].capitalize()} {m[2]}" + (f".{m[3]}" if m[3] else "")


def _model_version(model: str) -> tuple[str, tuple[int, ...]]:
    m = re.fullmatch(r"claude-([a-z]+)-(\d+)(?:-(\d+))?", model)
    return (m[1], tuple(int(x) for x in m.groups()[1:] if x)) if m else (model, ())


def _predecessor(model: str, candidates) -> str | None:
    """Newest older version of the same model family among the candidates."""
    family, version = _model_version(model)
    older = [c for c in candidates
             if _model_version(c)[0] == family and _model_version(c)[1] < version]
    return max(older, key=lambda c: _model_version(c)[1], default=None)


def _compact_text(at: int) -> str:
    return f"bei etwa {_fmt_tokens_de(at)} Token" if at else "gar nicht (ausgeschaltet)"


def _notify_desktop(title: str, text: str) -> bool:
    """Desktop message that stays until clicked (urgency critical)."""
    try:
        return subprocess.run(
            ["notify-send", "-a", "Claude Token Monitor", "-u", "critical",
             "-i", str(HERE / "icon.png"), title, text],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            timeout=5, check=False,
        ).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def _limit_message(model: str, new: dict, known: dict) -> tuple[str, str] | None:
    """Message for a model whose limits changed since we last looked (or that
    is new), None if there is nothing to report. `known` maps model → record
    as stored in limits.json; user-wide settings only, no project overrides."""
    old = known.get(model)
    label, lines = _model_label(model), []
    title = f"{label}: Kontextgröße geändert"
    reference = old
    if old is None:
        prev = _predecessor(model, known)
        if prev is not None:
            reference = known[prev]
            title = f"{label}: andere Kontextgröße als {_model_label(prev)}"
    if reference is not None:
        if reference.get("window") != new["window"]:
            lines.append(
                f"Kontextfenster: {_fmt_tokens_de(new['window'])} Token "
                f"(vorher {_fmt_tokens_de(reference.get('window') or 0)}).")
        if reference.get("compact_at") != new["compact_at"]:
            lines.append(
                f"Komprimiert wird {_compact_text(new['compact_at'])} "
                f"(vorher {_compact_text(reference.get('compact_at') or 0)}).")
    if new["mark"] and (lines or (old or {}).get("mark") != new["mark"]):
        if not lines:
            title = f"{label}: Komprimierung vor deiner Rollover-Marke"
            lines.append(f"Komprimiert wird {_compact_text(new['compact_at'])}.")
        lines.append(
            f"Das ist vor deiner Rollover-Marke von {_fmt_tokens_de(new['mark'])} Token.")
    if not lines:
        return None
    if new["source"] == "auto":
        user = _read_json_cached(_claude_home() / "settings.json").get("modelSettings")
        saved = {
            _canonical_model(k): v["autoCompactWindow"]
            for k, v in (user.items() if isinstance(user, dict) else ())
            if isinstance(v, dict) and isinstance(v.get("autoCompactWindow"), int)
        }
        prev = _predecessor(model, saved)
        if prev is not None:
            lines.append(
                f"Für {_model_label(prev)} sind {_fmt_tokens_de(saved[prev])} gespeichert, "
                f"für {label} nichts. Übernehmen: im Chat /autocompact {saved[prev]} eingeben.")
        else:
            lines.append(
                f"Ändern: im Chat /autocompact {new['window']} eingeben.")
    return title, "\n".join(lines)


def _check_limits(snaps: list[dict], settings: dict) -> None:
    """Compare the user-wide limits of all models in use with the last known
    ones (limits.json) and report changes once."""
    in_use = {
        _canonical_model(s["model"]): s["context_window"]
        for s in snaps
        if isinstance(s.get("model"), str) and isinstance(s.get("context_window"), int)
        and s["context_window"] > 0 and s.get("session_active") and not s.get("is_worker")
    }
    if not in_use:
        return
    with _limits_lock:
        known = {k: v for k, v in _read_json_cached(LIMITS_STATE_PATH).items()
                 if isinstance(v, dict)}
        dirty = False
        for model, window in in_use.items():
            at, source = _compact_point(model, window, None)
            mark = window * settings["rollover_percent"] // 100
            new = {"window": window, "compact_at": at, "source": source,
                   "mark": mark if 0 < at < mark else 0}
            if known.get(model) == new:
                continue
            message = _limit_message(model, new, known)
            if message and settings["notify"]:
                _notify_desktop(*message)
            known[model] = new
            dirty = True
        if dirty:
            try:
                CONFIG_DIR.mkdir(parents=True, exist_ok=True)
                tmp = LIMITS_STATE_PATH.with_suffix(".json.tmp")
                tmp.write_text(json.dumps(known, indent=2))
                tmp.replace(LIMITS_STATE_PATH)
            except OSError as e:
                sys.stderr.write(f"[server] could not persist limits: {e}\n")


def _last_auto_compaction(path: str) -> tuple[int, float] | None:
    """(tokens before, seconds since the reply before it) of the newest
    automatic compaction near the end of a session file."""
    def ts(rec: dict) -> float | None:
        try:
            return datetime.fromisoformat(rec["timestamp"].replace("Z", "+00:00")).timestamp()
        except (KeyError, ValueError, AttributeError):
            return None

    try:
        lines, _ = _read_tail_lines(Path(path), CHAT_DETAIL_TAIL_MAX_BYTES)
    except OSError:
        return None
    last_reply, result = None, None
    for line in lines:
        if '"assistant"' not in line and '"compact_boundary"' not in line:
            continue
        try:
            rec = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(rec, dict):
            continue
        if rec.get("type") == "assistant":
            last_reply = ts(rec) or last_reply
        elif rec.get("subtype") == "compact_boundary":
            meta, when = rec.get("compactMetadata"), ts(rec)
            if not isinstance(meta, dict) or meta.get("trigger") != "auto":
                result = None  # a manual /compact is no evidence
            elif isinstance(meta.get("preTokens"), int):
                gap = when - last_reply if when and last_reply else 0.0
                result = (meta["preTokens"], gap)
    return result


def _check_observed_compaction(sid: str, snap: dict, settings: dict) -> None:
    """Report a compaction that came clearly earlier than the settings say —
    the safety net for limits we cannot see or that a new Claude Code version
    moved. Compactions from before the monitor started are not reported."""
    count = snap.get("compact_count") or 0
    seen = _compacts_seen.get(sid)
    _compacts_seen[sid] = count
    if seen is None or count <= seen or snap.get("is_worker"):
        return
    expected, path = snap.get("compact_at"), snap.get("session_path")
    if not path or expected is None:
        return
    hit = _last_auto_compaction(path)
    if hit is None or hit[1] >= IDLE_COMPACT_MIN_GAP_SEC:
        return
    if expected and hit[0] >= expected * 0.9:
        return
    if settings["notify"]:
        _notify_desktop(
            f"{_model_label(_canonical_model(snap.get('model') or '?'))}: "
            "früher komprimiert als erwartet",
            f"{_tilde(snap.get('session_cwd')) or sid}: komprimiert bei "
            f"{_fmt_tokens_de(hit[0])} Token, erwartet {_compact_text(expected)}.\n"
            "Die Grenze dieses Chats zeigt /autocompact ohne Wert.")


def _enrich_snapshot(snap: dict) -> dict:
    """Add session_path (absolute), the ~-shortened cwd, the cached
    workspace name (resolved by the sweeper) and the auto-compact point to
    the snapshot."""
    sid = snap.get("session_id")
    if not sid:
        return snap
    _apply_limits(snap, _load_settings()["limits"]["rollover_percent"])
    short = _tilde(snap.get("session_cwd"))
    if short and short != snap.get("session_cwd"):
        snap["session_cwd_short"] = short
    workspace = _workspace_by_sid.get(sid)
    if workspace is not None:
        snap["workspace"] = workspace
    cached = _path_cache.get(sid)
    if cached is None:
        path = _find_session_for_sid(sid)
        if path is not None:
            try:
                cached = str(path.resolve())
            except OSError:
                cached = str(path)
            _path_cache[sid] = cached
    if cached:
        snap["session_path"] = cached
        # Real file mtime = when this session was last written. The client uses
        # it to show the true data age and to flag stale (not-yet-refreshed)
        # cards, rather than timing from when the snapshot happened to arrive.
        try:
            snap["last_modified"] = os.path.getmtime(cached)
        except OSError:
            pass
    return snap


def _broadcast(event: dict) -> None:
    with _subscribers_lock:
        for q in list(_subscribers):
            try:
                q.put_nowait(event)
            except queue.Full:
                pass


# --- claude-tokens reader thread -----------------------------------------

def _spawn_tokens(cwd_to_watch: str | None, claude_tokens_bin: str) -> subprocess.Popen:
    cmd = [claude_tokens_bin]
    if cwd_to_watch:
        cmd += ["--cwd", cwd_to_watch]
    cmd += [
        "--all", "--follow", "--watch-new", "--require-open",
        "--wait", "--max-age", "999999", "--json",
    ]
    sys.stderr.write(f"[server] spawn: {' '.join(shlex.quote(c) for c in cmd)}\n")
    return subprocess.Popen(
        cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, bufsize=1
    )


def _reader_thread(cwd_to_watch: str | None, claude_tokens_bin: str) -> None:
    """Run claude-tokens, parse NDJSON, update state, broadcast diffs."""
    while True:
        try:
            proc = _spawn_tokens(cwd_to_watch, claude_tokens_bin)
        except FileNotFoundError:
            sys.stderr.write(
                f"[server] claude-tokens not found at {claude_tokens_bin}. "
                "Install it or pass --claude-tokens-bin.\n"
            )
            time.sleep(5)
            continue

        for line in proc.stdout:
            line = line.strip()
            if not line:
                continue
            try:
                snap = json.loads(line)
            except json.JSONDecodeError:
                continue
            sid = snap.get("session_id")
            if not sid:
                continue
            snap = _enrich_snapshot(snap)
            with _state_lock:
                _sessions[sid] = snap
            _broadcast({"type": "snapshot", "data": snap})

        sys.stderr.write("[server] claude-tokens exited; restarting in 2 s\n")
        try:
            err = proc.stderr.read() if proc.stderr else ""
            if err:
                sys.stderr.write(f"[server] stderr: {err[:500]}\n")
        except Exception:
            pass
        time.sleep(2)


# --- active-status sweeper ------------------------------------------------

def _is_claude_proc(pid_dir: Path) -> bool:
    """A process is a Claude Code instance if its exe lives under
    `claude/versions/` (native installer) or `@anthropic-ai/claude-code/` (npm
    layout). The `comm` name is unreliable (it can be "claude" or the bare
    version like "2.1.186", e.g. for `claude --resume`), so key off the exe
    path and fall back to comm. Our own binary is `claude-tokens` (no match)."""
    try:
        exe = os.readlink(pid_dir / "exe")
        if "/claude/versions/" in exe or "@anthropic-ai/claude-code/" in exe:
            return True
    except OSError:
        pass
    try:
        return (pid_dir / "comm").read_text().strip() == "claude"
    except OSError:
        return False


def _proc_window_id(pid_dir: Path) -> int | None:
    """X11 window ID of the terminal hosting a process. Terminals (xterm/VTE,
    also xfce4-terminal) export WINDOWID to their shells and the claude
    process inherits it — /proc/<pid>/environ names the exact window, no
    title heuristics needed. None when the terminal doesn't set WINDOWID
    (e.g. IDE-integrated terminals)."""
    try:
        environ = (pid_dir / "environ").read_bytes()
    except OSError:
        return None
    for entry in environ.split(b"\0"):
        if entry.startswith(b"WINDOWID="):
            try:
                return int(entry[len(b"WINDOWID="):])
            except ValueError:
                return None
    return None


def _proc_start_time(pid_dir: Path) -> str | None:
    """Field 22 (starttime) of /proc/<pid>/stat. comm (field 2) may contain
    spaces and parentheses, so count from the last ')'."""
    try:
        stat = (pid_dir / "stat").read_text()
    except OSError:
        return None
    fields = stat[stat.rfind(")") + 1:].split()
    return fields[19] if len(fields) > 19 else None


def _registered_session(pid_dir: Path) -> str | None:
    """Session id that Claude Code's own registry, ~/.claude/sessions/
    <pid>.json, binds this running process to (the sessionId is rewritten on
    /resume and /clear). A leftover file of a dead process whose pid got
    reused is told apart by procStart (= the kernel start time). None for
    older Claude Code versions that keep no registry."""
    try:
        entry = json.loads(
            (_claude_home() / "sessions" / f"{pid_dir.name}.json").read_text()
        )
    except (OSError, ValueError):
        return None
    if not isinstance(entry, dict):
        return None
    expected = entry.get("procStart")
    actual = _proc_start_time(pid_dir)
    if isinstance(expected, str) and actual is not None and actual != expected:
        return None
    sid = entry.get("sessionId")
    return sid if isinstance(sid, str) and sid else None


class _ClaudeProcs:
    """Snapshot of the running Claude Code processes. Where the session
    registry binds a process to a session id, liveness and the terminal
    window are exact PER SESSION — that is what keeps several sessions in one
    directory (and on one workspace) apart. Only the processes the registry
    does not account for (`unclaimed_*`) go through the per-directory
    heuristics. Mirrors the Rust CLI."""

    def __init__(self) -> None:
        # registered session id → WINDOWID of its terminal (None if unknown)
        self.window_by_sid: dict[str, int | None] = {}
        # per process cwd: how many unregistered processes / their WINDOWIDs
        self.unclaimed_counts: dict[str, int] = {}
        self.unclaimed_windows: dict[str, set[int]] = {}
        proc_root = Path("/proc")
        if not proc_root.is_dir():
            return
        for pid_dir in proc_root.iterdir():
            if not pid_dir.name.isdigit() or not _is_claude_proc(pid_dir):
                continue
            window = _proc_window_id(pid_dir)
            sid = _registered_session(pid_dir)
            if sid is not None:
                self.window_by_sid[sid] = window
                continue
            try:
                cwd = os.readlink(pid_dir / "cwd")
            except OSError:
                continue
            self.unclaimed_counts[cwd] = self.unclaimed_counts.get(cwd, 0) + 1
            if window is not None:
                self.unclaimed_windows.setdefault(cwd, set()).add(window)

    def is_registered(self, sid) -> bool:
        # sid may come straight from a request body — anything goes.
        return isinstance(sid, str) and sid in self.window_by_sid

    def unclaimed_below(self, root: str | None) -> int:
        """Unregistered processes whose cwd sits at or below root. The
        process chdirs around inside the project as the session cds and uses
        worktrees, so exact cwd equality would drop (and flicker) any session
        that left its launch directory; the stable invariant is 'somewhere
        below the launch dir'."""
        if not root:
            return 0
        return sum(
            n for cwd, n in self.unclaimed_counts.items() if _is_below(cwd, root)
        )

    def may_be_live(self, sid: str | None, cwd: str | None) -> bool:
        """Cheap liveness hint for the window matcher (no claimant ranking)."""
        return self.is_registered(sid) or self.unclaimed_below(cwd) > 0

    def window_ids(self, sid: str | None, cwd: str | None) -> set[int]:
        """Terminal windows that can host this session: exactly its own for a
        registered session, else those of the unregistered processes at or
        below its launch dir."""
        if self.is_registered(sid):
            window = self.window_by_sid[sid]
            return {window} if window is not None else set()
        if not cwd:
            return set()
        ids: set[int] = set()
        for proc_cwd, windows in self.unclaimed_windows.items():
            if _is_below(proc_cwd, cwd):
                ids |= windows
        return ids

    def foreign_window_ids(self, sid: str | None) -> set[int]:
        """Windows known to host OTHER registered sessions — the title
        heuristics must never land there."""
        return {
            window for other, window in self.window_by_sid.items()
            if other != sid and window is not None
        }


def _is_below(cwd: str, root: str) -> bool:
    """True if cwd equals root or lies inside its subtree."""
    return cwd == root or cwd.startswith(root.rstrip("/") + "/")


def _is_among_newest_k_claimants(
    sid: str,
    root: str | None,
    mtime: float | None,
    k: int,
    items: list[tuple[str, dict]],
    mtimes: dict[str, float | None],
    procs: _ClaudeProcs,
) -> bool:
    """True if fewer than k other tracked main sessions could claim the same
    processes AND are newer (mirrors the Rust liveness check: k running
    unregistered instances keep the k newest transcripts claiming them live;
    older claimants are finished sessions). Two sessions compete when their
    launch dirs are ancestor/descendant of each other — a process below the
    deeper root matches both. Registered sessions own a process of their own
    and do not compete."""
    if not root or k <= 0:
        return False
    newer = 0
    for osid, osnap in items:
        other = osnap.get("session_cwd") or ""
        if (
            osid != sid
            and not osnap.get("is_worker")
            and not procs.is_registered(osid)
            and other
            and (_is_below(other, root) or _is_below(root, other))
            and (mtimes.get(osid) or 0) > (mtime or 0)
        ):
            newer += 1
            if newer >= k:
                return False
    return True


# A finished worker's transcript never changes again, so file freshness is the
# only "still running" signal a subagent file has (mirrors the Rust CLI).
WORKER_FRESH_SEC = 120

# Workspace (X11 desktop) name per session, resolved by the sweeper via the
# same window matcher that ⚡ uses; _enrich_snapshot copies it into snapshots
# arriving from the reader thread so the card keeps its prefix between sweeps.
_workspace_by_sid: dict[str, str | None] = {}

# Chat titles feed the window matcher's disambiguation; reading them means a
# transcript tail read, so don't repeat that every 3-s sweep for every session.
_TITLE_CACHE_SEC = 60
_title_cache: dict[str, tuple[float, str | None]] = {}


def _cached_chat_title(sid: str) -> str | None:
    now = time.time()
    hit = _title_cache.get(sid)
    if hit is not None and now - hit[0] < _TITLE_CACHE_SEC:
        return hit[1]
    title = _chat_title_for_sid(sid)
    _title_cache[sid] = (now, title)
    return title


def _session_workspace(
    sid: str,
    snap: dict,
    windows: list[tuple[str, str, str, str]],
    desktops: dict[str, str],
    procs: _ClaudeProcs,
    live: bool,
) -> str | None:
    """Workspace name of the session's terminal/IDE window, or None."""
    cwd = snap.get("session_cwd")
    if not cwd:
        return None
    hit = _find_session_window(
        windows, cwd, _cached_chat_title(sid),
        session_live=live, claude_window_ids=procs.window_ids(sid, cwd),
        foreign_window_ids=procs.foreign_window_ids(sid),
    )
    if hit is None:
        return None
    return desktops.get(hit[1])


def _sweeper_thread() -> None:
    """claude-tokens emits a snapshot per token update. When a session closes,
    no further events come, so we never see session_active flip to false. This
    thread periodically re-checks liveness and broadcasts changed flags.
    """
    while True:
        time.sleep(3)
        with _state_lock:
            items = list(_sessions.items())
        limits = _load_settings()["limits"]
        procs = _ClaudeProcs()
        try:
            windows = _wmctrl_windows()
        except FileNotFoundError:
            windows = None
        desktops = _wmctrl_desktops() if windows else None
        # Re-stat all file mtimes first so the client's age stays exact even
        # between assistant events (e.g. while tool results stream in) — and
        # because the claimant ranking below needs every card's mtime, not
        # just the one currently being checked.
        fresh_mtimes: dict[str, float | None] = {}
        for sid, snap in items:
            new_mtime = snap.get("last_modified")
            path = snap.get("session_path")
            if path:
                try:
                    new_mtime = os.path.getmtime(path)
                except OSError:
                    pass
            fresh_mtimes[sid] = new_mtime
        for sid, snap in items:
            # Rebroadcast whenever the freshness or the active flag changed.
            new_mtime = fresh_mtimes[sid]
            if snap.get("is_worker"):
                # Workers have no process of their own: active while the
                # parent session's process runs (registry; else: the project
                # still has unregistered Claude processes) AND the transcript
                # was written recently.
                now_active = (
                    procs.may_be_live(
                        snap.get("parent_session_id"), snap.get("session_cwd")
                    )
                    and new_mtime is not None
                    and time.time() - new_mtime <= WORKER_FRESH_SEC
                )
            else:
                cwd = snap.get("session_cwd")
                # Exact via the session registry; the claimant ranking only
                # covers processes the registry does not account for.
                now_active = procs.is_registered(sid) or (
                    _is_among_newest_k_claimants(
                        sid, cwd, new_mtime, procs.unclaimed_below(cwd),
                        items, fresh_mtimes, procs,
                    )
                )
            # Ohne wmctrl (oder bei Fehlschlag) den letzten bekannten Wert
            # behalten, statt die Anzeige flackern zu lassen.
            workspace = snap.get("workspace")
            if windows is not None and desktops is not None:
                workspace = _session_workspace(
                    sid, snap, windows, desktops, procs, now_active,
                )
            _workspace_by_sid[sid] = workspace
            limits_changed = _apply_limits(snap, limits["rollover_percent"])
            _check_observed_compaction(sid, snap, limits)
            if (
                limits_changed
                or snap.get("session_active") != now_active
                or new_mtime != snap.get("last_modified")
                or snap.get("workspace") != workspace
            ):
                snap["session_active"] = now_active
                snap["last_modified"] = new_mtime
                if workspace is None:
                    snap.pop("workspace", None)
                else:
                    snap["workspace"] = workspace
                with _state_lock:
                    _sessions[sid] = snap
                _broadcast({"type": "snapshot", "data": snap})
        _check_limits([snap for _, snap in items], limits)


def _find_session_for_sid(sid: str) -> Path | None:
    projects = _claude_home() / "projects"
    if not projects.is_dir():
        return None
    for path in projects.rglob(f"{sid}.jsonl"):
        return path
    return None


# --- recent chats -----------------------------------------------------------
#
# Data source: the same ~/.claude/projects/<encoded-cwd>/<uuid>.jsonl files the
# CLI tails, read-only. Session files can reach tens of MB, so we never load
# one fully: the title (`ai-title` record) and cwd sit within the first few
# lines (head read), the latest `last-prompt` record and the conversation tail
# sit at the end (tail read). Per-file metadata is cached by (mtime, size).

CHATS_HEAD_BYTES = 131072
CHATS_TAIL_BYTES = 262144
CHATS_META_TAIL_BYTES = 65536
CHAT_DETAIL_TAIL_MAX_BYTES = 8 * 1024 * 1024
CHAT_TITLE_CHARS = 120
CHAT_LAST_PROMPT_CHARS = 160

# Main sessions are UUIDs; worker transcripts are named agent-<hex-id>.
_SID_RE = re.compile(r"(?:agent-)?[0-9a-fA-F][0-9a-fA-F-]{7,63}")
# User records whose text is tooling noise, not something the user typed:
# slash-command expansions (<command-name>/<command-message>/…), interrupt
# markers, hook caveats, local-command output wrappers.
_NON_PROMPT_RE = re.compile(r"^(<command-|<local-command-|\[Request interrupted|Caveat:)")

_chats_meta_lock = threading.Lock()
_chats_meta_cache: dict[str, tuple[float, int, dict]] = {}


def _read_head_lines(path: Path, max_bytes: int) -> list[str]:
    """First complete lines of a file, reading at most max_bytes."""
    with path.open("rb") as f:
        chunk = f.read(max_bytes)
    complete = len(chunk) < max_bytes
    lines = chunk.decode("utf-8", errors="replace").splitlines()
    if not complete and lines:
        lines.pop()  # last line may be cut mid-record
    return lines


def _read_tail_lines(path: Path, max_bytes: int) -> tuple[list[str], bool]:
    """Last complete lines of a file. Returns (lines, truncated) where
    truncated means the read did not start at the beginning of the file."""
    size = path.stat().st_size
    offset = max(0, size - max_bytes)
    with path.open("rb") as f:
        f.seek(offset)
        chunk = f.read(max_bytes)
    lines = chunk.decode("utf-8", errors="replace").splitlines()
    if offset > 0 and lines:
        lines.pop(0)  # first line may be cut mid-record
    return lines, offset > 0


def _snippet(text: str, limit: int) -> tuple[str, bool]:
    text = text.strip()
    if len(text) <= limit:
        return text, False
    return text[:limit].rstrip() + " …", True


def _is_worker_file(path: Path) -> bool:
    """True for subagent transcripts (<session>/subagents/agent-*.jsonl)."""
    return path.parent.name == "subagents"


# Claude Code wraps multi-line pastes: <pasted_content id="2df3">…</pasted_content id="2df3">
_PASTE_TAG_RE = re.compile(r'</?pasted_content id="[0-9a-fA-F]+">')


def _strip_paste_tags(text: str) -> str:
    return _PASTE_TAG_RE.sub("", text).strip()


def _is_real_user_text(rec: dict, allow_sidechain: bool = False) -> str | None:
    """The text the user actually typed, or None. Tool results arrive as user
    records with array content; meta/sidechain/command records are noise.
    In worker transcripts EVERY record is a sidechain record (the "user" is
    the spawning session's task prompt) — allow_sidechain lets those through."""
    if rec.get("type") != "user" or rec.get("isMeta"):
        return None
    if rec.get("isSidechain") and not allow_sidechain:
        return None
    content = (rec.get("message") or {}).get("content")
    if not isinstance(content, str):
        return None
    text = _strip_paste_tags(content)
    if not text or _NON_PROMPT_RE.match(text):
        return None
    return text


def _extract_chat_meta(path: Path) -> dict:
    """Title/cwd/last-prompt of one session file, cached by (mtime, size)."""
    try:
        st = path.stat()
    except OSError:
        return {}
    key = str(path)
    with _chats_meta_lock:
        hit = _chats_meta_cache.get(key)
        if hit and hit[0] == st.st_mtime and hit[1] == st.st_size:
            return hit[2]

    is_worker = _is_worker_file(path)
    meta: dict = {
        "title": None, "title_source": None,
        "cwd": None, "first_ts": None, "last_prompt": None,
        "is_worker": is_worker,
    }
    first_user_text = None
    try:
        for line in _read_head_lines(path, CHATS_HEAD_BYTES):
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(rec, dict):
                continue
            if meta["title"] is None and rec.get("type") == "ai-title":
                title = rec.get("aiTitle")
                if isinstance(title, str) and title.strip():
                    meta["title"], _ = _snippet(title, CHAT_TITLE_CHARS)
                    meta["title_source"] = "ai-title"
            if meta["cwd"] is None and isinstance(rec.get("cwd"), str):
                meta["cwd"] = rec["cwd"]
            if meta["first_ts"] is None and isinstance(rec.get("timestamp"), str):
                meta["first_ts"] = rec["timestamp"]
            if first_user_text is None:
                first_user_text = _is_real_user_text(rec, allow_sidechain=is_worker)
            if meta["title"] and meta["cwd"] and meta["first_ts"] and first_user_text:
                break
        if meta["title"] is None and first_user_text:
            meta["title"], _ = _snippet(first_user_text, CHAT_TITLE_CHARS)
            meta["title_source"] = "first_prompt"

        tail_lines, _tail_truncated = _read_tail_lines(path, CHATS_META_TAIL_BYTES)
        for line in reversed(tail_lines):
            if '"last-prompt"' not in line:
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(rec, dict) and rec.get("type") == "last-prompt":
                prompt = rec.get("lastPrompt")
                if isinstance(prompt, str) and prompt.strip():
                    meta["last_prompt"], _ = _snippet(prompt, CHAT_LAST_PROMPT_CHARS)
                break
    except OSError:
        return {}

    with _chats_meta_lock:
        _chats_meta_cache[key] = (st.st_mtime, st.st_size, meta)
    return meta


def _list_recent_chats(
    per_dir: int, total: int, show_workers: bool = False,
    favorites: set[str] | None = None,
    names: dict[str, str] | None = None,
) -> list[dict]:
    """The newest chats across all projects: per_dir newest per directory
    first, then the total newest of those overall (both limits combined).
    With show_workers, subagent transcripts compete for the same slots.
    Favorites (⭐) are always listed first, no matter how old — they neither
    count against nor compete for the per_dir/total slots."""
    projects = _claude_home() / "projects"
    if not projects.is_dir():
        return []
    favorites = favorites or set()
    names = names or {}
    # Worker favorites must stay visible even with the worker toggle off —
    # only non-favorite workers compete for slots (and only if enabled).
    scan_workers = show_workers or any(sid.startswith("agent-") for sid in favorites)

    fav_candidates: list[tuple[float, int, Path]] = []
    candidates: list[tuple[float, int, Path]] = []
    for proj_dir in projects.iterdir():
        if not proj_dir.is_dir():
            continue
        paths = list(proj_dir.glob("*.jsonl"))
        if scan_workers:
            paths.extend(proj_dir.glob("*/subagents/*.jsonl"))
        files: list[tuple[float, int, Path]] = []
        for path in paths:
            try:
                st = path.stat()
            except OSError:
                continue
            if st.st_size == 0:
                continue
            if path.stem in favorites:
                fav_candidates.append((st.st_mtime, st.st_size, path))
            elif show_workers or not _is_worker_file(path):
                files.append((st.st_mtime, st.st_size, path))
        files.sort(key=lambda t: t[0], reverse=True)
        candidates.extend(files[:per_dir])

    fav_candidates.sort(key=lambda t: t[0], reverse=True)
    candidates.sort(key=lambda t: t[0], reverse=True)

    with _state_lock:
        active_sids = {
            sid for sid, snap in _sessions.items() if snap.get("session_active")
        }

    now = time.time()
    chats: list[dict] = []

    def _append(mtime: float, size: int, path: Path, favorite: bool) -> bool:
        meta = _extract_chat_meta(path)
        if not meta or (not meta.get("title") and not meta.get("last_prompt")):
            return False  # empty warm-up session — let older ones move up
        sid = path.stem
        cwd = meta.get("cwd")
        chats.append({
            "session_id": sid,
            "cwd": cwd,
            "dir_name": Path(cwd).name if cwd else path.parent.name,
            "mtime": mtime,
            "age_seconds": max(0, int(now - mtime)),
            "title": meta.get("title"),
            "title_source": meta.get("title_source"),
            "last_prompt": meta.get("last_prompt"),
            "size_bytes": size,
            "active": sid in active_sids,
            "is_worker": bool(meta.get("is_worker")),
            "favorite": favorite,
            "custom_name": names.get(sid),
        })
        return True

    for mtime, size, path in fav_candidates:
        _append(mtime, size, path, favorite=True)
    listed = 0
    for mtime, size, path in candidates:
        if listed >= total:
            break
        if _append(mtime, size, path, favorite=False):
            listed += 1
    return chats


def _latest_ai_title(path: Path) -> str | None:
    """The most recent aiTitle in a session file. Claude Code keeps the
    terminal window title in sync with it (e.g. "✳ Review next prompt …"),
    so for a busy session it is the only reliable window-match candidate —
    the cwd is no longer part of the terminal title then. Reads the larger
    tail window: a single tool-heavy turn easily pushes the last ai-title
    record beyond the small metadata tail."""
    try:
        lines, _ = _read_tail_lines(path, CHATS_TAIL_BYTES)
    except OSError:
        return None
    for line in reversed(lines):
        if '"ai-title"' not in line:
            continue
        try:
            rec = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(rec, dict) and rec.get("type") == "ai-title":
            aititle = rec.get("aiTitle")
            if isinstance(aititle, str) and aititle.strip():
                return aititle.strip()
    return None


def _chat_message(rec: dict, is_worker: bool) -> tuple[str, str] | None:
    """(role, text) of a record the conversation view shows — what the user
    typed or the assistant's text answer — else None (tool calls/results,
    meta records, interrupt placeholders, …)."""
    user_text = _is_real_user_text(rec, allow_sidechain=is_worker)
    if user_text:
        return "user", user_text
    if rec.get("type") != "assistant" or (rec.get("isSidechain") and not is_worker):
        return None
    msg = rec.get("message") or {}
    if msg.get("model") == "<synthetic>":
        return None  # interrupt/error placeholder, no real content
    content = msg.get("content")
    if not isinstance(content, list):
        return None
    parts = [
        b.get("text", "") for b in content
        if isinstance(b, dict) and b.get("type") == "text"
    ]
    joined = "\n".join(p for p in parts if p).strip()
    return ("assistant", joined) if joined else None


def _last_lines(
    messages: list[tuple[str, str, str | None]], max_lines: int,
) -> tuple[list[dict], int]:
    """The trailing messages that hold the last max_lines text lines, in
    chronological order and in full — only the oldest one is cut at its head
    if needed (cut_head). Returns (messages, lines still missing): > 0 means
    the given messages did not hold enough lines."""
    picked: list[dict] = []
    remaining = max_lines
    for role, text, ts in reversed(messages):
        if remaining <= 0:
            break
        text_lines = text.split("\n")
        cut = len(text_lines) > remaining
        if cut:
            text_lines = text_lines[-remaining:]
        picked.append({"role": role, "ts": ts, "text": "\n".join(text_lines), "cut_head": cut})
        remaining -= len(text_lines)
    picked.reverse()
    return picked, remaining


def _extract_chat_detail(path: Path, max_lines: int) -> dict:
    """The end of the conversation for the detail view: the messages holding
    the last max_lines text lines ("Letzte Zeilen"), shown in full — before,
    every message was cut after 400 characters, which hid exactly the end of
    a long final answer (e.g. the path of a handover file). The tail read
    grows until it holds enough lines (tool-heavy turns push messages far
    apart), reaches the file start or CHAT_DETAIL_TAIL_MAX_BYTES. partial =
    older parts of the chat are not shown."""
    is_worker = _is_worker_file(path)
    max_bytes = CHATS_TAIL_BYTES
    while True:
        lines, truncated = _read_tail_lines(path, max_bytes)
        messages: list[tuple[str, str, str | None]] = []
        for line in lines:
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(rec, dict):
                continue
            msg = _chat_message(rec, is_worker)
            if msg is not None:
                messages.append((msg[0], msg[1], rec.get("timestamp")))
        picked, missing = _last_lines(messages, max_lines)
        if missing <= 0 or not truncated or max_bytes >= CHAT_DETAIL_TAIL_MAX_BYTES:
            break
        max_bytes *= 4
    partial = truncated or len(picked) < len(messages) or bool(picked and picked[0]["cut_head"])
    return {"messages": picked, "partial": partial}


# --- chat search ------------------------------------------------------------
#
# 🔍 in the recent-chats window: searches ONLY the chats the window lists
# (the client sends their sids), but each of them completely — the search
# must find old mentions, not just the tail the detail view shows. Searched
# is what the conversation view shows (user prompts + assistant text, see
# _chat_message) plus title and own name, case-insensitive. The query is a
# boolean expression (_parse_query), evaluated per chat.

CHAT_SEARCH_QUERY_MAX = 200
CHAT_SEARCH_MAX_SIDS = CHATS_TOTAL_MAX + CHATS_FAVORITES_MAX
CHAT_SEARCH_SNIPPETS = 3
CHAT_SEARCH_CONTEXT_CHARS = 70
CHAT_SEARCH_CACHE_MAX = 5000

_chat_search_lock = threading.Lock()
# (file, term) → (mtime, size, {"lines": [...], "snippets": [...]})
_chat_search_cache: dict[tuple[str, str], tuple[float, int, dict]] = {}

# Search expression: words, "exact phrases", AND/OR/NOT and parentheses.
# Operators only count in capitals (German aliases too) — a lowercase
# "und"/"and" stays an ordinary search word. Juxtaposition means AND, and
# AND binds tighter than OR: `a OR b c` = `a OR (b AND c)`.
_QUERY_OPERATORS = {
    "AND": "and", "UND": "and",
    "OR": "or", "ODER": "or",
    "NOT": "not", "NICHT": "not",
}


class _QueryError(ValueError):
    """Malformed search expression; the message is shown to the user."""


def _tokenize_query(query: str) -> list[tuple[str, str]]:
    """(kind, text) tokens: kind is "term", "and", "or", "not", "(" or ")"."""
    tokens: list[tuple[str, str]] = []
    i, n = 0, len(query)
    while i < n:
        ch = query[i]
        if ch.isspace():
            i += 1
        elif ch in "()":
            tokens.append((ch, ch))
            i += 1
        elif ch == '"':
            end = query.find('"', i + 1)
            if end < 0:
                raise _QueryError("Anführungszeichen nicht geschlossen")
            phrase = " ".join(query[i + 1:end].split())
            if phrase:
                tokens.append(("term", phrase))
            i = end + 1
        else:
            j = i
            while j < n and not query[j].isspace() and query[j] not in '()"':
                j += 1
            word = query[i:j]
            tokens.append((_QUERY_OPERATORS.get(word, "term"), word))
            i = j
    return tokens


def _parse_query(query: str):
    """Syntax tree of a search expression: ("term", lowercased text),
    ("not", node), ("and", [nodes]) or ("or", [nodes])."""
    tokens = _tokenize_query(query)
    if not any(kind == "term" for kind, _ in tokens):
        raise _QueryError("kein Suchbegriff")
    pos = 0

    def peek() -> str | None:
        return tokens[pos][0] if pos < len(tokens) else None

    def parse_or():
        nonlocal pos
        items = [parse_and()]
        while peek() == "or":
            pos += 1
            items.append(parse_and())
        return items[0] if len(items) == 1 else ("or", items)

    def parse_and():
        nonlocal pos
        items = [parse_not()]
        while peek() in ("and", "not", "term", "("):
            if peek() == "and":
                pos += 1
            items.append(parse_not())
        return items[0] if len(items) == 1 else ("and", items)

    def parse_not():
        nonlocal pos
        if peek() == "not":
            pos += 1
            return ("not", parse_not())
        return parse_atom()

    def parse_atom():
        nonlocal pos
        kind = peek()
        if kind == "term":
            pos += 1
            return ("term", tokens[pos - 1][1].lower())
        if kind == "(":
            pos += 1
            node = parse_or()
            if peek() != ")":
                raise _QueryError("Klammer „(“ nicht geschlossen")
            pos += 1
            return node
        if kind is None:
            raise _QueryError(f"nach „{tokens[pos - 1][1]}“ fehlt ein Suchbegriff")
        if kind == ")":
            raise _QueryError("leere Klammer oder Suchbegriff fehlt vor „)“")
        raise _QueryError(f"vor „{tokens[pos][1]}“ fehlt ein Suchbegriff")

    tree = parse_or()
    if pos < len(tokens):  # only a surplus ")" can stop parse_or early
        raise _QueryError("„)“ ohne passende „(“")
    return tree


def _query_terms(node, negated: bool = False, terms: dict | None = None) -> dict[str, bool]:
    """term → True if it occurs at least once NOT negated (in expression
    order). Only those terms are highlighted and yield snippets."""
    if terms is None:
        terms = {}
    kind = node[0]
    if kind == "term":
        terms[node[1]] = terms.get(node[1], False) or not negated
    elif kind == "not":
        _query_terms(node[1], not negated, terms)
    else:
        for child in node[1]:
            _query_terms(child, negated, terms)
    return terms


def _eval_query(node, present) -> bool:
    kind = node[0]
    if kind == "term":
        return present(node[1])
    if kind == "not":
        return not _eval_query(node[1], present)
    if kind == "and":
        return all(_eval_query(child, present) for child in node[1])
    return any(_eval_query(child, present) for child in node[1])


def _search_snippet(text: str, idx: int, length: int) -> str:
    """The hit with some context, whitespace collapsed to one line."""
    start = max(0, idx - CHAT_SEARCH_CONTEXT_CHARS)
    end = min(len(text), idx + length + CHAT_SEARCH_CONTEXT_CHARS)
    snippet = " ".join(text[start:end].split())
    return ("… " if start > 0 else "") + snippet + (" …" if end < len(text) else "")


def _prefilterable(terms: list[str]) -> bool:
    """Raw-line pre-filter `term in line.lower()` before JSON parsing: valid
    because the session files store non-ASCII unescaped — but not for terms
    with quotes, backslashes or control characters, which JSON escapes."""
    return all(t.isprintable() and '"' not in t and "\\" not in t for t in terms)


def _search_terms_cached(path: Path, terms: list[str]) -> dict[str, dict]:
    """Per-term occurrences in one file, cached per (file, term) by
    (mtime, size) — refining an expression only scans for the new terms."""
    st = path.stat()
    out: dict[str, dict] = {}
    missing: list[str] = []
    with _chat_search_lock:
        for term in terms:
            hit = _chat_search_cache.get((str(path), term))
            if hit and hit[0] == st.st_mtime and hit[1] == st.st_size:
                out[term] = hit[2]
            else:
                missing.append(term)
    if missing:
        found = _scan_terms(path, missing)
        with _chat_search_lock:
            if len(_chat_search_cache) + len(found) > CHAT_SEARCH_CACHE_MAX:
                _chat_search_cache.clear()
            for term, result in found.items():
                _chat_search_cache[(str(path), term)] = (st.st_mtime, st.st_size, result)
        out.update(found)
    return out


def _match_chat(tree, terms: dict[str, bool], found: dict[str, dict], title: str) -> dict | None:
    """Result for one chat if the expression holds, else None. A term is
    present if it occurs in any message or in the title/own name — the
    expression is evaluated per chat, not per message. hits = messages
    containing a non-negated term; snippets = the first occurrence of each
    such term, filled up to CHAT_SEARCH_SNIPPETS, in chat order."""
    if not _eval_query(tree, lambda t: bool(found[t]["lines"]) or t in title):
        return None
    positive = [t for t, pos in terms.items() if pos and found[t]["lines"]]
    lines: set[int] = set()
    for term in positive:
        lines.update(found[term]["lines"])
    chosen: dict[int, dict] = {}
    for term in positive:
        first = found[term]["snippets"][0]
        chosen.setdefault(first["line"], first)
    rest = sorted((sn for t in positive for sn in found[t]["snippets"]), key=lambda sn: sn["line"])
    for sn in rest:
        if len(chosen) >= CHAT_SEARCH_SNIPPETS:
            break
        chosen.setdefault(sn["line"], sn)
    return {
        "hits": len(lines),
        "snippets": [
            {k: v for k, v in sn.items() if k != "line"} for _, sn in sorted(chosen.items())
        ],
        "in_title": any(pos and t in title for t, pos in terms.items()),
    }

def _session_paths_for_sids(wanted: set[str]) -> dict[str, Path]:
    """sid → session file for the given sids, in ONE walk over the same
    globs as _list_recent_chats (an rglob per sid would be far slower)."""
    projects = _claude_home() / "projects"
    found: dict[str, Path] = {}
    if not projects.is_dir():
        return found
    scan_workers = any(sid.startswith("agent-") for sid in wanted)
    for proj_dir in projects.iterdir():
        if not proj_dir.is_dir():
            continue
        paths = list(proj_dir.glob("*.jsonl"))
        if scan_workers:
            paths.extend(proj_dir.glob("*/subagents/*.jsonl"))
        for path in paths:
            if path.stem in wanted and path.stem not in found:
                found[path.stem] = path
    return found


def _scan_terms(path: Path, terms: list[str]) -> dict[str, dict]:
    """One streamed pass over the whole file: for each (lowercased) term the
    line numbers of the messages containing it and the first
    CHAT_SEARCH_SNIPPETS of them as snippets."""
    is_worker = _is_worker_file(path)
    prefilter = _prefilterable(terms)
    found: dict[str, dict] = {t: {"lines": [], "snippets": []} for t in terms}
    with path.open("rb") as f:
        for lineno, raw in enumerate(f):
            line = raw.decode("utf-8", errors="replace")
            if prefilter:
                low = line.lower()
                if not any(t in low for t in terms):
                    continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(rec, dict):
                continue
            msg = _chat_message(rec, is_worker)
            if msg is None:
                continue
            role, text = msg
            low_text = text.lower()
            for term in terms:
                idx = low_text.find(term)
                if idx < 0:
                    continue
                entry = found[term]
                entry["lines"].append(lineno)
                if len(entry["snippets"]) < CHAT_SEARCH_SNIPPETS:
                    entry["snippets"].append({
                        "line": lineno,
                        "role": role,
                        "ts": rec.get("timestamp"),
                        "text": _search_snippet(text, idx, len(term)),
                    })
    return found


# --- window management (wmctrl) --------------------------------------------
#
# Both the ⚡ (focus terminal) and 📁 (open directory) actions target the
# workspace a project lives on: `wmctrl -ia` activates a window AND switches
# to its desktop, so finding the right window is the whole job. While a
# session runs, Claude Code replaces the terminal title with the current chat
# title, so matching needs the ai-title in addition to the cwd.

_IDE_CLASSES = (
    "code", "cursor", "windsurf", "vscodium", "code-oss",
    "jetbrains", "intellij", "pycharm", "webstorm", "phpstorm",
    "goland", "rustrover", "rider", "datagrip", "android-studio",
    "sublime_text", "atom", "zed",
    # Obsidian-Plugins starten claude headless (SDK-Modus, kein Terminal) —
    # das Vault-Fenster IST dann das Fenster der Session.
    "obsidian",
)
_TERM_CLASSES = (
    "terminal", "alacritty", "kitty", "konsole", "xterm",
    "wezterm", "tilix", "guake", "tabby", "rxvt", "urxvt",
    "gnome-terminal", "xfce4-terminal", "qterminal", "foot",
)
_FILE_MANAGER_CLASSES = (
    "nautilus", "dolphin", "thunar", "nemo", "pcmanfm",
    "caja", "spacefm", "krusader",
)


def _wmctrl_windows() -> list[tuple[str, str, str, str]] | None:
    """Parsed `wmctrl -lx` lines as (win_id, desktop, wm_class, title).
    Raises FileNotFoundError if wmctrl is missing; returns None on failure."""
    result = subprocess.run(
        ["wmctrl", "-lx"], capture_output=True, text=True, check=False
    )
    if result.returncode != 0:
        return None
    windows = []
    for line in result.stdout.splitlines():
        parts = line.split(None, 4)
        if len(parts) < 5:
            continue
        win_id, desktop, wm_class, _host, title = parts
        windows.append((win_id, desktop, wm_class, title))
    return windows


def _wmctrl_desktops() -> dict[str, str] | None:
    """Desktop number → workspace name from `wmctrl -d`, None on failure.
    Line format: `N  * DG: WxH  VP: x,y  WA: x,y WxH  NAME` — the name is
    everything after the 9th whitespace-separated field."""
    try:
        proc = subprocess.run(
            ["wmctrl", "-d"], capture_output=True, text=True, check=False
        )
    except FileNotFoundError:
        return None
    if proc.returncode != 0:
        return None
    desktops: dict[str, str] = {}
    for line in proc.stdout.splitlines():
        parts = line.split(None, 9)
        if len(parts) == 10:
            desktops[parts[0]] = parts[9]
    return desktops or None


def _activate_window(win_id: str) -> None:
    """Raise + focus a window; wmctrl also switches to its desktop."""
    subprocess.run(
        ["wmctrl", "-ia", win_id],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False,
    )


# Terminal title of a running session that has no ai-title (yet). Only used
# as a last-resort match when it identifies exactly one window.
_GENERIC_BUSY_TITLE = "Claude Code"


def _win_id_int(win_id: str) -> int:
    """wmctrl window id ("0x02e00041") as int, -1 if unparseable — WINDOWID
    in a process environment is decimal, wmctrl prints hex."""
    try:
        return int(win_id, 16)
    except ValueError:
        return -1


def _find_session_window(
    windows: list[tuple[str, str, str, str]], cwd: str, chat_title: str | None,
    session_live: bool = False, claude_window_ids: set[int] | None = None,
    foreign_window_ids: set[int] | None = None,
) -> tuple[str, str] | None:
    """Best (win_id, desktop) for a session's IDE/terminal window, or None.

    Exact match first: `claude_window_ids` (from _ClaudeProcs.window_ids) are
    the windows whose terminal hosts this session's claude process — exactly
    one for a session in Claude Code's registry, so several sessions in the
    same directory stay apart. If one of them is in the window list, that IS
    the session's window; titles never enter into it. Only for unregistered
    processes (older Claude Code) can there be several, narrowed by chat
    title. Everything below is the heuristic fallback for when WINDOWID is
    unavailable (dead session, IDE-integrated terminal); it skips
    `foreign_window_ids` — terminals known to host OTHER sessions.

    Only terminal/IDE-class windows are considered: activating a window also
    switches to ITS workspace, so a weak match on e.g. a browser tab that
    happens to mention the directory name would jump to the wrong workspace.

    Match strength: chat title (identifies THE session's window) > full cwd —
    both absolute and ~-abbreviated, terminals title themselves with `~/…` —
    > bare directory basename. If nothing matches and the session is live,
    fall back to the generic "✳ Claude Code" terminal title that sessions
    without an ai-title carry, but only when it is unambiguous.

    Ties are broken by workspace affinity: two sessions can carry the SAME
    ai-title (e.g. both started from a handover-review prompt), giving two
    identical terminal titles that X11 cannot tell apart (xfce4-terminal is a
    single daemon, so window PIDs don't help either). Project windows cluster
    per workspace, though — so the candidate wins whose desktop also holds
    other windows (file manager, idle terminals, any class) that mention the
    session's cwd in their title. That still misfires when both terminals sit
    on the SAME workspace — hence the WINDOWID fast path above."""
    if claude_window_ids:
        exact = [w for w in windows if _win_id_int(w[0]) in claude_window_ids]
        if len(exact) > 1 and chat_title is not None:
            titled = [w for w in exact if chat_title in w[3]]
            if titled:
                exact = titled
        if exact:
            return exact[0][0], exact[0][1]
    home = str(Path.home())
    cwd_tilde = "~" + cwd[len(home):] if cwd.startswith(home + "/") else None
    cwd_basename = Path(cwd).name
    candidates: list[tuple[int, str, str]] = []
    generic_busy: list[tuple[str, str]] = []
    for win_id, desktop, wm_class, title in windows:
        cls_lower = wm_class.lower()
        is_ide = any(ide in cls_lower for ide in _IDE_CLASSES)
        is_term = any(t in cls_lower for t in _TERM_CLASSES)
        if not is_ide and not is_term:
            continue
        if foreign_window_ids and _win_id_int(win_id) in foreign_window_ids:
            continue
        score = 10 if is_ide else 5
        if chat_title is not None and chat_title in title:
            score += 20
        elif cwd in title or (cwd_tilde and cwd_tilde in title):
            score += 10
        elif cwd_basename in title:
            score += 0
        else:
            if is_term and _GENERIC_BUSY_TITLE in title:
                generic_busy.append((win_id, desktop))
            continue
        candidates.append((score, win_id, desktop))
    if candidates:
        best = max(score for score, _, _ in candidates)
        top = [c for c in candidates if c[0] == best]
        if len(top) > 1:
            def workspace_affinity(candidate: tuple[int, str, str]) -> int:
                _, cand_id, cand_desktop = candidate
                return sum(
                    1 for w_id, w_desktop, _cls, w_title in windows
                    if w_id != cand_id and w_desktop == cand_desktop
                    and (cwd in w_title
                         or (cwd_tilde and cwd_tilde in w_title)
                         or cwd_basename in w_title)
                )
            # Stable sort: bei gleicher Affinität bleibt die wmctrl-Reihenfolge.
            top.sort(key=workspace_affinity, reverse=True)
        _, win_id, desktop = top[0]
        return win_id, desktop
    if session_live and len(generic_busy) == 1:
        return generic_busy[0]
    return None


def _find_file_manager_window(
    windows: list[tuple[str, str, str, str]], path: str
) -> str | None:
    """A file-manager window already showing `path` (title = the shown
    directory, possibly via a differently-prefixed route, e.g. a symlink)."""
    basename = Path(path).name
    for win_id, _desktop, wm_class, title in windows:
        if not any(fm in wm_class.lower() for fm in _FILE_MANAGER_CLASSES):
            continue
        if path in title or title.rstrip("/").endswith("/" + basename):
            return win_id
    return None


# --- handover injection (xdotool) -------------------------------------------
#
# The ↻ button used to only copy the rollover prompt; now the server can
# deliver it straight into the session's terminal: clipboard → focus the
# exact window → paste keystroke → Return. Injection is deliberately limited
# to the exact WINDOWID match (never the title heuristic): typing into a
# guessed window would be far worse than falling back to a plain copy.
# Requires xdotool; without it (or without an exact window) the prompt is
# only copied, as before.

HANDOVER_FILENAME = "HANDOVER.md"


def _xdotool(*args: str) -> bool:
    """Run xdotool; False on failure. Raises FileNotFoundError if missing."""
    result = subprocess.run(
        ["xdotool", *args], capture_output=True, text=True, check=False
    )
    return result.returncode == 0


def _active_window_id() -> int:
    """X11 id of the currently focused window, -1 if unknown."""
    result = subprocess.run(
        ["xdotool", "getactivewindow"], capture_output=True, text=True, check=False
    )
    try:
        return int(result.stdout.strip())
    except ValueError:
        return -1


def _set_selections(text: str) -> bool:
    """Put text into CLIPBOARD and PRIMARY. Both matter: VTE terminals paste
    CLIPBOARD via Ctrl+Shift+V, xterm pastes PRIMARY via Shift+Insert."""
    ok = False
    for sel in ("clipboard", "primary"):
        try:
            p = subprocess.Popen(["xclip", "-selection", sel], stdin=subprocess.PIPE)
            p.communicate(input=text.encode())
            ok = ok or (p.returncode == 0 and sel == "clipboard")
        except FileNotFoundError:
            return False
    return ok


def _clipboard_text() -> str | None:
    """Current CLIPBOARD content, None if unreadable."""
    try:
        result = subprocess.run(
            ["xclip", "-o", "-selection", "clipboard"],
            capture_output=True, timeout=2, check=False,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return None
    if result.returncode != 0:
        return None
    return result.stdout.decode("utf-8", errors="replace")


def _exact_session_window(cwd: str, sid: str | None) -> tuple[str, str] | None:
    """(win_id, wm_class) of the terminal hosting this session's running
    claude process — exact WINDOWID match only, no title heuristics. Sessions
    in Claude Code's registry resolve to their own window even when several
    run in the same directory; only unregistered processes (older Claude
    Code) are narrowed by chat title (as in ⚡)."""
    try:
        windows = _wmctrl_windows()
    except FileNotFoundError:
        return None
    if not windows:
        return None
    ids = _ClaudeProcs().window_ids(sid, cwd)
    if not ids:
        return None
    exact = [w for w in windows if _win_id_int(w[0]) in ids]
    if len(exact) > 1 and sid:
        title = _chat_title_for_sid(sid)
        if title:
            titled = [w for w in exact if title in w[3]]
            if titled:
                exact = titled
    # Still ambiguous = a guess, and this window gets typed into.
    if len(exact) != 1:
        return None
    win_id, _desktop, wm_class, _title = exact[0]
    return win_id, wm_class


def _user_text_since(path: str, offset: int) -> str | None:
    """Last real user prompt written to a session file after byte `offset`,
    including one that was queued behind a running turn."""
    try:
        with open(path, "rb") as f:
            f.seek(offset)
            chunk = f.read(CHATS_TAIL_BYTES)
    except OSError:
        return None
    last = None
    for line in chunk.decode("utf-8", errors="replace").splitlines():
        try:
            rec = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(rec, dict):
            continue
        if rec.get("type") == "queue-operation" and rec.get("operation") == "enqueue":
            queued = rec.get("content")
            if isinstance(queued, str) and not queued.lstrip().startswith("<task-notification"):
                last = _strip_paste_tags(queued) or last
        else:
            last = _is_real_user_text(rec) or last
    return last


def _session_is_waiting(sid: str) -> bool:
    """True while a question or permission dialog is open in the session
    (Claude Code's registry says so). Keystrokes would answer the dialog, so
    nothing may be injected then. Older versions without the field: False."""
    try:
        entries = list((_claude_home() / "sessions").glob("*.json"))
    except OSError:
        return False
    for path in entries:
        if _registered_session(Path("/proc") / path.stem) != sid:
            continue
        try:
            if json.loads(path.read_text()).get("status") == "waiting":
                return True
        except (OSError, ValueError, AttributeError):
            continue
    return False


SUBMIT_ATTEMPTS = 3
SUBMIT_WAIT_SEC = 1.5


def _submit_prompt(
    win_id: str, sid: str, path: str | None, offset: int, text: str
) -> bool | None:
    """Press Return until the pasted prompt shows up in the session file.

    Claude Code (seen with 2.1.358) swallows the first Return after a
    multi-line paste, however long we wait before pressing it; a second one
    submits. So: press, look, and press again only if nothing arrived. The
    record is written within a fraction of a second, also for a prompt queued
    behind a running turn. Each press requires that our window still has the
    focus and that no dialog is open.

    Returns whether the text that arrived is ours (False = something else was
    submitted — warn!), None if nothing was submitted as far as we can tell."""
    norm = lambda t: " ".join(t.split())  # noqa: E731 — whitespace-insensitive
    for _ in range(SUBMIT_ATTEMPTS if path else 1):
        if _active_window_id() != _win_id_int(win_id) or _session_is_waiting(sid):
            return None
        if not _xdotool("key", "--clearmodifiers", "Return"):
            return None
        deadline = time.time() + SUBMIT_WAIT_SEC
        while path and time.time() < deadline:
            time.sleep(0.1)
            arrived = _user_text_since(path, offset)
            if arrived is not None:
                if arrived.startswith("[Pasted text"):
                    return None  # placeholder instead of the text — can't tell
                return norm(arrived) == norm(text)
    return None


def _inject_input(win_id: str, wm_class: str, mode: str, text: str) -> str | None:
    """Deliver input into a terminal window.
    mode "paste": text is already in the selections, send the paste keystroke
    (bracketed paste keeps multi-line prompts from submitting early). Does
    not submit — that is _submit_prompt's job.
    mode "type": type text directly (single-line only, e.g. "/exit") and
    submit it with Return.
    Returns an error string, or None on success. Keystrokes go through XTEST
    (focused window), so we verify the focus actually arrived first — if the
    user switched windows meanwhile, we abort rather than type elsewhere."""
    _activate_window(win_id)
    target = _win_id_int(win_id)
    for _ in range(20):  # wmctrl -ia is async; give the WM up to 1 s
        time.sleep(0.05)
        if _active_window_id() == target:
            break
    else:
        return "Terminal-Fenster bekam den Fokus nicht"
    if mode == "paste":
        # The clipboard is shared with everything else on the desktop: a copy
        # (or a terminal's copy-on-select) between setting it and pasting
        # would inject foreign text — seen in the codex-token-monitor's live
        # test. Re-check right before the keystroke and refuse rather than
        # paste the wrong thing.
        for _ in range(2):
            if _clipboard_text() == text:
                break
            _set_selections(text)
        else:
            return "Zwischenablage wurde gerade anderweitig belegt"
        # VTE & friends bind Ctrl+Shift+V; xterm has no clipboard binding and
        # pastes PRIMARY via Shift+Insert instead.
        keys = "shift+Insert" if "xterm" in wm_class.lower() else "ctrl+shift+v"
        if not _xdotool("key", "--clearmodifiers", keys):
            return "paste keystroke failed"
        time.sleep(0.3)  # let the TUI ingest the paste
        return None
    if not _xdotool("type", "--clearmodifiers", "--delay", "40", text):
        return "typing failed"
    time.sleep(0.3)  # let the TUI ingest the input before submitting
    if not _xdotool("key", "--clearmodifiers", "Return"):
        return "return keystroke failed"
    return None


# All monitor windows carry this title prefix (index.html, help.html,
# chats.html). The /sticky endpoint only touches windows matching it, so it
# cannot be used to modify arbitrary windows.
STICKY_TITLE_PREFIX = "Claude Token Monitor"


def _make_windows_sticky(title: str) -> int:
    """Pin every monitor window whose title contains `title` to all
    workspaces. Retries briefly — right after window.open the X window may
    not be mapped yet. Returns the number of windows pinned."""
    for _ in range(6):
        windows = _wmctrl_windows()
        if windows is None:
            return 0
        stuck = 0
        for win_id, _desktop, _cls, wtitle in windows:
            if title in wtitle:
                subprocess.run(
                    ["wmctrl", "-i", "-r", win_id, "-b", "add,sticky"],
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                    check=False,
                )
                stuck += 1
        if stuck:
            return stuck
        time.sleep(0.3)
    return 0


def _chat_title_for_sid(sid) -> str | None:
    """Latest ai-title of a session, given a client-supplied sid (validated).
    Falls back to the first ai-title from the file head (where Claude Code
    writes it early on) when the tail read doesn't reach one anymore."""
    if not isinstance(sid, str) or not _SID_RE.fullmatch(sid):
        return None
    session_path = _find_session_for_sid(sid)
    if session_path is None:
        return None
    title = _latest_ai_title(session_path)
    if title:
        return title
    meta = _extract_chat_meta(session_path)
    if meta.get("title_source") == "ai-title" and meta.get("title"):
        # Drop a truncation ellipsis — the remaining prefix still substring-
        # matches the window title, the "…" would not.
        return meta["title"].removesuffix(" …")
    return None


# --- HTTP handler ---------------------------------------------------------

class Handler(http.server.BaseHTTPRequestHandler):
    server_version = "claude-token-display/0.1"

    def log_message(self, fmt: str, *args) -> None:
        sys.stderr.write(f"[http] {self.address_string()} - {fmt % args}\n")

    def do_GET(self) -> None:
        url = urlparse(self.path)
        if url.path == "/":
            self._serve_file(HERE / "index.html", "text/html; charset=utf-8")
        elif url.path.startswith("/static/"):
            self._serve_static(url.path[len("/static/"):])
        elif url.path == "/events":
            self._serve_events()
        elif url.path == "/scope":
            self._json_ok(extra={"scope": _scope, "scope_short": _tilde(_scope)})
        elif url.path == "/settings":
            self._serve_settings()
        elif url.path == "/plan":
            self._serve_plan()
        elif url.path == "/readme":
            self._serve_file(HERE / "README.md", "text/markdown; charset=utf-8")
        elif url.path == "/readme-main":
            self._serve_file(HERE.parent / "README.md", "text/markdown; charset=utf-8")
        elif url.path == "/help":
            self._serve_file(HERE / "help.html", "text/html; charset=utf-8")
        elif url.path == "/chats":
            self._serve_file(HERE / "chats.html", "text/html; charset=utf-8")
        elif url.path == "/chats-data":
            self._serve_chats_data(url)
        elif url.path == "/chat-detail":
            self._serve_chat_detail(url)
        elif url.path == "/handover-status":
            self._serve_handover_status(url)
        elif url.path in ("/icon.png", "/favicon.ico"):
            self._serve_file(HERE / "icon.png", "image/png")
        else:
            self.send_error(404, "not found")

    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length", "0"))
        raw = self.rfile.read(length) if length else b"{}"
        try:
            body = json.loads(raw.decode() or "{}")
        except json.JSONDecodeError:
            self.send_error(400, "bad json")
            return

        if self.path == "/open-readme-dir":
            self._handle_open_dir({"path": str(HERE)})
        elif self.path == "/open-dir":
            self._handle_open_dir(body)
        elif self.path == "/focus-terminal":
            self._handle_focus_terminal(body)
        elif self.path == "/copy":
            self._handle_copy(body)
        elif self.path == "/settings":
            self._handle_update_settings(body)
        elif self.path == "/sticky":
            self._handle_sticky(body)
        elif self.path == "/chat-delete":
            self._handle_chat_delete(body)
        elif self.path == "/chat-favorite":
            self._handle_chat_favorite(body)
        elif self.path == "/chat-rename":
            self._handle_chat_rename(body)
        elif self.path == "/chat-search":
            self._handle_chat_search(body)
        elif self.path == "/handover":
            self._handle_handover(body)
        elif self.path == "/session-exit":
            self._handle_session_exit(body)
        else:
            self.send_error(404, "not found")

    # --- helpers ---

    def _serve_file(self, path: Path, ctype: str) -> None:
        try:
            data = path.read_bytes()
        except FileNotFoundError:
            self.send_error(404)
            return
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _serve_static(self, fname: str) -> None:
        static_root = HERE / "static"
        safe = static_root / fname
        if not safe.resolve().is_relative_to(static_root):
            self.send_error(403)
            return
        ctype = "application/octet-stream"
        if fname.endswith(".js"):
            ctype = "application/javascript; charset=utf-8"
        elif fname.endswith(".css"):
            ctype = "text/css; charset=utf-8"
        elif fname.endswith(".html"):
            ctype = "text/html; charset=utf-8"
        elif fname.endswith(".md"):
            ctype = "text/markdown; charset=utf-8"
        self._serve_file(safe, ctype)

    def _serve_events(self) -> None:
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "keep-alive")
        self.end_headers()

        q: queue.Queue = queue.Queue(maxsize=256)
        with _subscribers_lock:
            _subscribers.append(q)

        try:
            with _state_lock:
                snapshots = list(_sessions.values())
            for snap in snapshots:
                self._sse_send({"type": "snapshot", "data": snap})

            last_heartbeat = time.time()
            while True:
                try:
                    event = q.get(timeout=SSE_HEARTBEAT_SEC)
                    self._sse_send(event)
                except queue.Empty:
                    pass
                if time.time() - last_heartbeat > SSE_HEARTBEAT_SEC:
                    try:
                        self.wfile.write(b": ping\n\n")
                        self.wfile.flush()
                    except (BrokenPipeError, ConnectionResetError):
                        break
                    last_heartbeat = time.time()
        finally:
            with _subscribers_lock:
                if q in _subscribers:
                    _subscribers.remove(q)

    def _sse_send(self, event: dict) -> None:
        try:
            payload = json.dumps(event)
            self.wfile.write(f"data: {payload}\n\n".encode())
            self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            raise

    def _handle_open_dir(self, body: dict) -> None:
        path = body.get("path", "")
        if not path or not Path(path).is_dir():
            self.send_error(400, "missing or invalid 'path'")
            return

        # Land on the project's workspace instead of dropping the file manager
        # onto whatever desktop happens to be active: focus an existing file-
        # manager window for the path if there is one, otherwise switch to the
        # desktop of the session's terminal before opening a new one. Without
        # wmctrl this gracefully degrades to a plain xdg-open.
        windows = None
        try:
            windows = _wmctrl_windows()
        except FileNotFoundError:
            pass
        if windows:
            existing = _find_file_manager_window(windows, path)
            if existing:
                _activate_window(existing)
                self._json_ok(extra={"focused": True})
                return
            sid = body.get("sid")
            procs = _ClaudeProcs()
            hit = _find_session_window(
                windows, path, _chat_title_for_sid(sid),
                session_live=procs.may_be_live(sid, path),
                claude_window_ids=procs.window_ids(sid, path),
                foreign_window_ids=procs.foreign_window_ids(sid),
            )
            if hit and hit[1].isdigit():
                subprocess.run(
                    ["wmctrl", "-s", hit[1]],
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False,
                )

        try:
            subprocess.Popen(
                ["xdg-open", path],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
        except FileNotFoundError:
            self.send_error(500, "xdg-open not installed")
            return
        self._json_ok()

    def _handle_focus_terminal(self, body: dict) -> None:
        cwd = body.get("cwd", "")
        if not cwd:
            self.send_error(400, "missing 'cwd'")
            return
        try:
            windows = _wmctrl_windows()
        except FileNotFoundError:
            self.send_error(500, "wmctrl not installed")
            return
        if windows is None:
            self._json_ok(extra={"warning": "wmctrl -lx failed"})
            return
        sid = body.get("sid")
        procs = _ClaudeProcs()
        hit = _find_session_window(
            windows, cwd, _chat_title_for_sid(sid),
            session_live=procs.may_be_live(sid, cwd),
            claude_window_ids=procs.window_ids(sid, cwd),
            foreign_window_ids=procs.foreign_window_ids(sid),
        )
        if hit is None:
            self._json_ok(extra={"warning": "no matching IDE/terminal window found"})
            return
        _activate_window(hit[0])
        self._json_ok()

    def _handle_copy(self, body: dict) -> None:
        text = body.get("text", "")
        if not text:
            self.send_error(400, "missing 'text'")
            return
        for cmd in (["xclip", "-selection", "clipboard"], ["wl-copy"]):
            try:
                p = subprocess.Popen(cmd, stdin=subprocess.PIPE)
                p.communicate(input=text.encode())
                if p.returncode == 0:
                    self._json_ok()
                    return
            except FileNotFoundError:
                continue
        self.send_error(500, "no clipboard tool found (install xclip or wl-clipboard)")

    def _serve_settings(self) -> None:
        body = json.dumps(_load_settings()).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _handle_update_settings(self, body: dict) -> None:
        current = _load_settings()
        pw_in = (body.get("plan_widget") or {})
        if isinstance(pw_in.get("enabled"), bool):
            current["plan_widget"]["enabled"] = pw_in["enabled"]
        if isinstance(pw_in.get("consent_acknowledged"), bool):
            current["plan_widget"]["consent_acknowledged"] = pw_in["consent_acknowledged"]
        rows_in = pw_in.get("rows") or {}
        if isinstance(rows_in, dict):
            for k, v in rows_in.items():
                if isinstance(v, bool):
                    current["plan_widget"]["rows"][k] = v
        ch_in = body.get("chats") or {}
        if isinstance(ch_in, dict):
            if "per_dir" in ch_in:
                current["chats"]["per_dir"] = _clamp_int(
                    ch_in["per_dir"], 1, CHATS_PER_DIR_MAX, current["chats"]["per_dir"])
            if "detail_lines" in ch_in:
                current["chats"]["detail_lines"] = _clamp_int(
                    ch_in["detail_lines"], 1, CHAT_DETAIL_LINES_MAX,
                    current["chats"]["detail_lines"])
            if "total" in ch_in:
                current["chats"]["total"] = _clamp_int(
                    ch_in["total"], 1, CHATS_TOTAL_MAX, current["chats"]["total"])
            if isinstance(ch_in.get("active_first"), bool):
                current["chats"]["active_first"] = ch_in["active_first"]
            if isinstance(ch_in.get("show_workers"), bool):
                current["chats"]["show_workers"] = ch_in["show_workers"]
            if isinstance(ch_in.get("only_favorites"), bool):
                current["chats"]["only_favorites"] = ch_in["only_favorites"]
            if isinstance(ch_in.get("only_hits"), bool):
                current["chats"]["only_hits"] = ch_in["only_hits"]
        win_in = body.get("windows") or {}
        if isinstance(win_in, dict) and isinstance(win_in.get("sticky"), bool):
            current["windows"]["sticky"] = win_in["sticky"]
        disp_in = body.get("display") or {}
        if isinstance(disp_in, dict) and disp_in.get("sort") in DISPLAY_SORT_MODES:
            current["display"]["sort"] = disp_in["sort"]
        _merge_limits(body.get("limits"), current["limits"])
        try:
            _save_settings(current)
        except OSError as e:
            self.send_error(500, f"could not persist settings: {e}")
            return
        global _plan_cache, _plan_cache_ts
        with _plan_cache_lock:
            _plan_cache = None
            _plan_cache_ts = 0.0
        self._json_ok(extra={"settings": current})

    def _serve_plan(self) -> None:
        settings = _load_settings()
        if not settings["plan_widget"]["enabled"]:
            self.send_response(403)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps({
                "error": "plan widget not opted in", "code": "disabled",
            }).encode())
            return

        data, _exit_code = _get_plan_cached(_claude_tokens_bin)
        body = json.dumps(data).encode()
        self.send_response(200)  # always 200; UI reads `code`
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _serve_chats_data(self, url) -> None:
        settings = _load_settings()["chats"]
        params = parse_qs(url.query)
        per_dir = _clamp_int(
            (params.get("per_dir") or [None])[0],
            1, CHATS_PER_DIR_MAX, settings["per_dir"])
        total = _clamp_int(
            (params.get("total") or [None])[0],
            1, CHATS_TOTAL_MAX, settings["total"])
        show_workers = settings["show_workers"]
        favorites = set(settings["favorites"])
        names = settings["names"]
        body = json.dumps({
            "per_dir": per_dir,
            "total": total,
            "show_workers": show_workers,
            "chats": _list_recent_chats(
                per_dir, total, show_workers, favorites, names),
        }).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _serve_chat_detail(self, url) -> None:
        sid = (parse_qs(url.query).get("sid") or [""])[0]
        # Strict sid validation; the file is then resolved exclusively via the
        # glob under ~/.claude/projects — never from a client-supplied path.
        if not _SID_RE.fullmatch(sid):
            self.send_error(400, "invalid 'sid'")
            return
        path = _find_session_for_sid(sid)
        if path is None:
            self.send_error(404, "session not found")
            return
        max_lines = _clamp_int(
            (parse_qs(url.query).get("lines") or [None])[0],
            1, CHAT_DETAIL_LINES_MAX, _load_settings()["chats"]["detail_lines"])
        meta = _extract_chat_meta(path)
        try:
            detail = _extract_chat_detail(path, max_lines)
        except OSError:
            self.send_error(500, "could not read session file")
            return
        body = json.dumps({
            "session_id": sid,
            "cwd": meta.get("cwd"),
            "title": meta.get("title"),
            "is_worker": bool(meta.get("is_worker")),
            "messages": detail["messages"],
            "partial": detail["partial"],
        }).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _handle_chat_search(self, body: dict) -> None:
        query = body.get("query")
        sids = body.get("sids")
        if (not isinstance(query, str) or not query.strip()
                or len(query) > CHAT_SEARCH_QUERY_MAX):
            self._send_json({"ok": False, "error": "Suchbegriff fehlt oder ist zu lang"}, 400)
            return
        # Only the chats the window lists are searched — the client sends
        # their sids. Same strict validation as /chat-detail; the files are
        # resolved exclusively under ~/.claude/projects.
        if (not isinstance(sids, list) or len(sids) > CHAT_SEARCH_MAX_SIDS
                or not all(isinstance(s, str) and _SID_RE.fullmatch(s) for s in sids)):
            self.send_error(400, "invalid 'sids'")
            return
        try:
            tree = _parse_query(query)
        except _QueryError as exc:
            self._send_json({"ok": False, "error": str(exc)}, 400)
            return
        terms = _query_terms(tree)
        names = _load_settings()["chats"]["names"]
        paths = _session_paths_for_sids(set(sids))
        results: dict[str, dict] = {}
        for sid, path in paths.items():
            # Title as the list shows it: own name and/or the automatic title.
            title = "\n".join(
                t for t in (names.get(sid), _extract_chat_meta(path).get("title")) if t
            ).lower()
            try:
                found = _search_terms_cached(path, list(terms))
            except OSError:
                continue  # deleted/unreadable meanwhile — simply no hit
            match = _match_chat(tree, terms, found, title)
            if match:
                results[sid] = match
        self._send_json({
            "ok": True,
            "query": query.strip(),
            "terms": [t for t, positive in terms.items() if positive],
            "searched": len(paths),
            "results": results,
        })

    def _handle_chat_delete(self, body: dict) -> None:
        sid = body.get("sid", "")
        # Same strict sid validation as /chat-detail; the file is resolved
        # exclusively via the glob under ~/.claude/projects — never from a
        # client-supplied path.
        if not isinstance(sid, str) or not _SID_RE.fullmatch(sid):
            self.send_error(400, "invalid 'sid'")
            return
        path = _find_session_for_sid(sid)
        if path is None:
            self.send_error(404, "session not found")
            return
        with _state_lock:
            active = bool((_sessions.get(sid) or {}).get("session_active"))
        if active:
            self.send_error(409, "session is running")
            return
        try:
            path.unlink()
        except OSError:
            self.send_error(500, "could not delete session file")
            return
        with _chats_meta_lock:
            _chats_meta_cache.pop(str(path), None)
        with _state_lock:
            _sessions.pop(sid, None)
        # A deleted chat cannot stay pinned or named — drop stale entries.
        settings = _load_settings()
        dirty = False
        if sid in settings["chats"]["favorites"]:
            settings["chats"]["favorites"].remove(sid)
            dirty = True
        if sid in settings["chats"]["names"]:
            del settings["chats"]["names"][sid]
            dirty = True
        if dirty:
            try:
                _save_settings(settings)
            except OSError:
                pass  # the file is gone either way; the entry is pruned on next save
        self._json_ok(extra={"deleted": sid})

    def _handle_chat_favorite(self, body: dict) -> None:
        sid = body.get("sid", "")
        # Same strict sid validation as /chat-detail; favorites are only ever
        # resolved back to files via the glob under ~/.claude/projects.
        if not isinstance(sid, str) or not _SID_RE.fullmatch(sid):
            self.send_error(400, "invalid 'sid'")
            return
        want = body.get("favorite")
        if not isinstance(want, bool):
            self.send_error(400, "invalid 'favorite'")
            return
        settings = _load_settings()
        favs: list = settings["chats"]["favorites"]
        if want and sid not in favs:
            if len(favs) >= CHATS_FAVORITES_MAX:
                self.send_error(409, "too many favorites")
                return
            favs.append(sid)
        elif not want and sid in favs:
            favs.remove(sid)
        try:
            _save_settings(settings)
        except OSError as e:
            self.send_error(500, f"could not persist settings: {e}")
            return
        self._json_ok(extra={"sid": sid, "favorite": want})

    def _handle_chat_rename(self, body: dict) -> None:
        sid = body.get("sid", "")
        # Same strict sid validation as /chat-detail; names are keyed by sid
        # only and never resolved to paths, but a garbage key would still
        # bloat the config file forever.
        if not isinstance(sid, str) or not _SID_RE.fullmatch(sid):
            self.send_error(400, "invalid 'sid'")
            return
        name = body.get("name")
        if not isinstance(name, str):
            self.send_error(400, "invalid 'name'")
            return
        name = name.strip()[:CHATS_NAME_MAX_CHARS]
        settings = _load_settings()
        names: dict = settings["chats"]["names"]
        if name:
            if sid not in names and len(names) >= CHATS_NAMES_MAX:
                self.send_error(409, "too many named chats")
                return
            names[sid] = name
        else:
            names.pop(sid, None)  # empty name clears the custom name
        try:
            _save_settings(settings)
        except OSError as e:
            self.send_error(500, f"could not persist settings: {e}")
            return
        self._json_ok(extra={"sid": sid, "name": name or None})

    def _session_snap(self, sid) -> dict | None:
        """Validated snapshot copy for a client-supplied sid, or None (the
        caller then answers 400/404). cwd/title are always taken from our own
        state, never from the request body."""
        if not isinstance(sid, str) or not _SID_RE.fullmatch(sid):
            return None
        with _state_lock:
            snap = _sessions.get(sid)
            return dict(snap) if snap else None

    def _handle_handover(self, body: dict) -> None:
        """Deliver the rollover prompt straight into the session's terminal.
        Falls back to a plain clipboard copy (injected=false + reason) when
        xdotool is missing, the session is not running or no exact terminal
        window (WINDOWID) is known — e.g. IDE-integrated terminals."""
        sid = body.get("sid", "")
        text = body.get("text", "")
        snap = self._session_snap(sid)
        if snap is None:
            self.send_error(404, "unknown session")
            return
        if not isinstance(text, str) or not text.strip():
            self.send_error(400, "missing 'text'")
            return
        cwd = snap.get("session_cwd")
        if not cwd:
            self.send_error(404, "session has no cwd")
            return
        if not _set_selections(text):
            self.send_error(500, "no clipboard tool found (install xclip)")
            return

        def fallback(reason: str) -> None:
            _set_selections(text)  # may hold the one-line variant by now
            self._json_ok(extra={"injected": False, "copied": True, "reason": reason})

        if not snap.get("session_active"):
            fallback("Session läuft nicht")
            return
        # xdotool BEFORE resolving/activating the window — otherwise we would
        # steal the focus first and only then notice we cannot type anything.
        if shutil.which("xdotool") is None:
            fallback("xdotool nicht installiert")
            return
        hit = _exact_session_window(cwd, sid)
        if hit is None:
            fallback("kein exaktes Terminal-Fenster (WINDOWID) gefunden")
            return
        if _session_is_waiting(sid):
            fallback("im Chat ist eine Rückfrage offen")
            return
        session_path = snap.get("session_path")
        try:
            size_before = os.path.getsize(session_path) if session_path else 0
        except OSError:
            size_before = 0
        started = time.time()
        try:
            # One line on purpose: line breaks make xfce4-terminal ask
            # "potentially unsafe paste" whenever bracketed paste is off, and
            # make Claude Code swallow the first Return. The prompt reads the
            # same without them.
            one_line = " ".join(text.split())
            err = (
                _inject_input(hit[0], hit[1], "paste", one_line)
                if _set_selections(one_line) else "keine Zwischenablage verfügbar"
            )
        except FileNotFoundError:
            fallback("xdotool nicht installiert")
            return
        if err:
            fallback(err)
            return
        verified = _submit_prompt(hit[0], sid, session_path, size_before, text)
        if verified is False:
            sys.stderr.write("[server] handover: submitted text differs from the prompt!\n")
        self._json_ok(extra={"injected": True, "started": started, "verified": verified})

    def _serve_handover_status(self, url) -> None:
        """Progress probe for the client after a /handover injection: mtimes
        of HANDOVER.md in the session cwd and of the session file, plus the
        server clock (all times from one clock, so the client can compare)."""
        sid = (parse_qs(url.query).get("sid") or [""])[0]
        snap = self._session_snap(sid)
        if snap is None:
            self.send_error(404, "unknown session")
            return
        cwd = snap.get("session_cwd")
        if not cwd:
            self.send_error(404, "session has no cwd")
            return
        handover_mtime = 0.0
        try:
            handover_mtime = os.path.getmtime(os.path.join(cwd, HANDOVER_FILENAME))
        except OSError:
            pass
        session_mtime = snap.get("last_modified") or 0.0
        path = snap.get("session_path")
        if path:
            try:
                session_mtime = os.path.getmtime(path)
            except OSError:
                pass
        body = json.dumps({
            "sid": sid,
            "active": bool(snap.get("session_active")),
            "handover_mtime": handover_mtime,
            "session_mtime": session_mtime,
            "now": time.time(),
        }).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _handle_session_exit(self, body: dict) -> None:
        """Type /exit into the session's terminal (after the user confirmed on
        the card). Same exact-window-only policy as /handover — no window, no
        typing."""
        sid = body.get("sid", "")
        snap = self._session_snap(sid)
        if snap is None:
            self.send_error(404, "unknown session")
            return
        cwd = snap.get("session_cwd")
        if not cwd:
            self.send_error(404, "session has no cwd")
            return
        if not snap.get("session_active"):
            self.send_error(409, "session is not running")
            return
        if shutil.which("xdotool") is None:
            self.send_error(500, "xdotool not installed")
            return
        hit = _exact_session_window(cwd, sid)
        if hit is None:
            self.send_error(404, "no exact terminal window (WINDOWID)")
            return
        if _session_is_waiting(sid):
            self.send_error(409, "a dialog is open in the session")
            return
        try:
            err = _inject_input(hit[0], hit[1], "type", "/exit")
        except FileNotFoundError:
            self.send_error(500, "xdotool not installed")
            return
        if err:
            self.send_error(500, err)
            return
        self._json_ok(extra={"exited": sid})

    def _handle_sticky(self, body: dict) -> None:
        title = body.get("title", "")
        if not isinstance(title, str) or not title.startswith(STICKY_TITLE_PREFIX):
            self.send_error(400, "invalid 'title'")
            return
        if not _load_settings()["windows"]["sticky"]:
            self._json_ok(extra={"skipped": "disabled"})
            return
        try:
            stuck = _make_windows_sticky(title)
        except FileNotFoundError:
            self._json_ok(extra={"warning": "wmctrl not installed"})
            return
        self._json_ok(extra={"stuck": stuck})

    def _send_json(self, payload, status: int = 200) -> None:
        body = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _json_ok(self, extra: dict | None = None) -> None:
        payload = {"ok": True}
        if extra:
            payload.update(extra)
        body = json.dumps(payload).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class ThreadedHTTPServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def main() -> int:
    import argparse

    parser = argparse.ArgumentParser(description="claude-token-display HTTP/SSE bridge")
    parser.add_argument(
        "cwd", nargs="?", default=None,
        help="Project directory to watch (omit for system-wide view of all Claude sessions)",
    )
    parser.add_argument(
        "--port", type=int,
        default=int(os.environ.get("CLAUDE_TOKEN_DISPLAY_PORT") or DEFAULT_PORT),
    )
    parser.add_argument(
        "--claude-tokens-bin",
        default=os.environ.get("CLAUDE_TOKENS_BIN") or "claude-tokens",
    )
    args = parser.parse_args()

    if args.cwd is not None and not Path(args.cwd).is_dir():
        sys.stderr.write(f"[server] cwd does not exist: {args.cwd}\n")
        return 2

    global _scope, _claude_tokens_bin
    _scope = str(Path(args.cwd).resolve()) if args.cwd else None
    _claude_tokens_bin = args.claude_tokens_bin

    t1 = threading.Thread(
        target=_reader_thread, args=(args.cwd, args.claude_tokens_bin), daemon=True
    )
    t1.start()
    t2 = threading.Thread(target=_sweeper_thread, daemon=True)
    t2.start()

    server = ThreadedHTTPServer(("127.0.0.1", args.port), Handler)
    sys.stderr.write(f"[server] listening on http://127.0.0.1:{args.port}\n")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        sys.stderr.write("\n[server] shutting down\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
