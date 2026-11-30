#!/usr/bin/env python3
"""Tixo Renewal interactive management menu.

Pure stdlib (no third-party TUI dependency) -- a numbered text menu with ANSI colors that
degrade gracefully (auto-disabled when not a real tty, e.g. piped output, NO_COLOR set, or a
dumb terminal) and a `--status` flag for noninteractive automation (just delegates to the
existing `status` subcommand's output).

Every action here either calls an EXISTING renewal_cli.py function directly (never
re-implements its safety logic) or shells out via a list-of-arguments subprocess call (NEVER
shell=True with interpolated user input, to rule out command injection through any
operator-typed value -- GB amounts, interval minutes, confirmation strings).
"""
from __future__ import annotations

import argparse
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path

sys.path.insert(0, os.path.dirname(__file__))

import analytics
import hostinfo
import inventory as inv
import inventory_sync as isync
import nodes as nodes_mod
import policy as pol
import renewal_cli
import uninstaller as un
import shadow_monitor as sm
import virtualizor_info as vinfo
import hostnet
import hostnet_sync
import traffic_analytics
import emergency_policy as emp
import telegram_config as tgc
import web_config as wcfg

GITHUB_API_LATEST_RELEASE = "https://api.github.com/repos/TheTixoCloud/tixo-renewal/releases/latest"
DEFAULT_DISPLAY_TZ = "Asia/Tehran"
# v1.11.0: conservative default for a read-only, informational warning color only -- never
# used to act on anything (no governor/fan/BIOS changes). Real server-grade Xeon/EPYC
# packages are typically rated for sustained operation above this; it exists to draw an
# operator's eye, not to assert a hardware spec.
CPU_TEMP_WARNING_CELSIUS = 80

BANNER = r"""
 ████████╗██╗██╗  ██╗ ██████╗      ██████╗██╗      ██████╗ ██╗   ██╗██████╗
 ╚══██╔══╝██║╚██╗██╔╝██╔═══██╗    ██╔════╝██║     ██╔═══██╗██║   ██║██╔══██╗
    ██║   ██║ ╚███╔╝ ██║   ██║    ██║     ██║     ██║   ██║██║   ██║██║  ██║
    ██║   ██║ ██╔██╗ ██║   ██║    ██║     ██║     ██║   ██║██║   ██║██║  ██║
    ██║   ██║██╔╝ ██╗╚██████╔╝    ╚██████╗███████╗╚██████╔╝╚██████╔╝██████╔╝
    ╚═╝   ╚═╝╚═╝  ╚═╝ ╚═════╝      ╚═════╝╚══════╝ ╚═════╝  ╚═════╝ ╚═════╝
                      C O N T R O L   C E N T E R
"""
BANNER_FALLBACK = r"""
  ========================================
   T I X O C L O U D   CONTROL CENTER
  ========================================
"""

DEFAULT_DASHBOARD_REFRESH_MIN = isync.DEFAULT_REFRESH_INTERVAL_MIN
DEFAULT_USAGE_THRESHOLD_PERCENT = Decimal("90")


def dashboard_settings_path(config_dir: str) -> str:
    return os.path.join(config_dir, "dashboard-settings.json")


def load_dashboard_settings(config_dir: str) -> dict:
    path = dashboard_settings_path(config_dir)
    if not os.path.exists(path):
        return {"refresh_interval_minutes": DEFAULT_DASHBOARD_REFRESH_MIN,
                "usage_threshold_percent": str(DEFAULT_USAGE_THRESHOLD_PERCENT)}
    try:
        import json
        data = json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return {"refresh_interval_minutes": DEFAULT_DASHBOARD_REFRESH_MIN,
                "usage_threshold_percent": str(DEFAULT_USAGE_THRESHOLD_PERCENT)}
    data.setdefault("refresh_interval_minutes", DEFAULT_DASHBOARD_REFRESH_MIN)
    data.setdefault("usage_threshold_percent", str(DEFAULT_USAGE_THRESHOLD_PERCENT))
    return data


def validate_usage_threshold_percent(value) -> Decimal:
    try:
        d = Decimal(str(value).strip())
    except (InvalidOperation, ValueError):
        raise ValueError(f"not a valid number: {value!r}")
    if not (0 <= d <= 100):
        raise ValueError("usage threshold must be between 0 and 100")
    return d


def save_dashboard_settings(config_dir: str, refresh_interval_minutes=None,
                             usage_threshold_percent=None) -> None:
    current = load_dashboard_settings(config_dir)
    if refresh_interval_minutes is not None:
        current["refresh_interval_minutes"] = renewal_cli.validate_interval_minutes(
            refresh_interval_minutes, min_minutes=1, max_minutes=1440)
    if usage_threshold_percent is not None:
        current["usage_threshold_percent"] = str(validate_usage_threshold_percent(usage_threshold_percent))
    import json
    path = dashboard_settings_path(config_dir)
    tmp = path + ".tmp"
    Path(tmp).write_text(json.dumps(current, indent=2) + "\n")
    os.replace(tmp, path)


# ---------- timezone DISPLAY only -- never touches the host's actual system timezone --------

def display_settings_path(config_dir: str) -> str:
    return os.path.join(config_dir, "display-settings.json")


def load_display_tz(config_dir: str) -> str:
    """Display-only setting, stored separately from policy.json (which is schema-validated
    business-rule config) -- never affects the host's actual timezone, never written to by
    anything except the menu's own timezone-configuration action."""
    import json
    path = display_settings_path(config_dir)
    if not os.path.exists(path):
        return DEFAULT_DISPLAY_TZ
    try:
        return json.loads(Path(path).read_text()).get("display_tz", DEFAULT_DISPLAY_TZ)
    except (ValueError, OSError):
        return DEFAULT_DISPLAY_TZ


def validate_timezone_name(name: str) -> str:
    """Raises ValueError for anything zoneinfo can't resolve -- never persists an invalid
    name. stdlib only (Python 3.9+'s zoneinfo), no third-party dependency."""
    from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
    name = name.strip()
    try:
        ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError) as e:
        raise ValueError(f"not a valid IANA timezone name: {name!r} ({e})")
    return name


def save_display_tz(config_dir: str, tz_name: str) -> None:
    validated = validate_timezone_name(tz_name)
    import json
    path = display_settings_path(config_dir)
    Path(config_dir).mkdir(parents=True, exist_ok=True)
    tmp = path + ".tmp"
    Path(tmp).write_text(json.dumps({"display_tz": validated}, indent=2) + "\n")
    os.replace(tmp, path)


def format_local_time(iso_utc_str: str, tz_name: str = DEFAULT_DISPLAY_TZ) -> str:
    """Pure display conversion -- the stored timestamp (always UTC ISO-8601 throughout this
    project) is never altered, only how it's PRINTED. Falls back to the raw UTC string if the
    timezone name or the stored timestamp is malformed, rather than raising in a dashboard
    render (never let a display bug crash the menu).

    v1.7.0: when the configured display timezone is Asia/Tehran, dates are additionally shown
    using the Jalali (Persian solar) calendar alongside the Gregorian clock time -- the
    underlying wall-clock time (hour/minute/second, correctly DST/UTC-offset-adjusted via
    zoneinfo) is identical either way; only the CALENDAR used for the date portion differs.
    Any other timezone keeps the plain Gregorian format."""
    from zoneinfo import ZoneInfo
    try:
        dt = datetime.fromisoformat(iso_utc_str)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        local = dt.astimezone(ZoneInfo(tz_name))
        if tz_name == "Asia/Tehran":
            import jalali
            jalali_date = jalali.format_jalali_date(local)
            return f"{jalali_date} {local.strftime('%H:%M:%S %Z')} (Jalali)"
        return f"{local.strftime('%Y-%m-%d %H:%M:%S %Z')}"
    except Exception:
        return f"{iso_utc_str} (UTC)"


# ---------- terminal/color helpers (pure, testable) -----------------------------------------

def supports_color() -> bool:
    if os.environ.get("NO_COLOR"):
        return False
    if not sys.stdout.isatty():
        return False
    return os.environ.get("TERM", "") not in ("", "dumb")


def is_interactive() -> bool:
    return sys.stdin.isatty() and sys.stdout.isatty()


def supports_unicode() -> bool:
    encoding = getattr(sys.stdout, "encoding", None) or ""
    return "utf" in encoding.lower()


def render_banner(style: "Style") -> str:
    banner = BANNER if supports_unicode() else BANNER_FALLBACK
    return f"{style.BOLD}{style.ACCENT}{banner}{style.RESET}"


def clear_screen() -> None:
    """ANSI clear + cursor-home. NEVER called in noninteractive mode (checked by every
    caller via is_interactive() first) -- a piped/redirected output stream must never have
    control codes dumped into it."""
    if is_interactive():
        sys.stdout.write("\033[2J\033[H")
        sys.stdout.flush()


class Style:
    """ANSI codes, all-empty when color is unsupported -- every caller just uses these
    constants unconditionally, so there is exactly one place that decides color on/off.

    v1.5.0 theme: RED is the TixoCloud brand accent (headings, banner, the active section
    title) on a conceptually dark-gray background terminal; GRAY is used for secondary/
    de-emphasized text (replacing the old default-white-everywhere look). GREEN/YELLOW/RED
    remain the status-indicator colors (good/caution/bad) -- unrelated to the brand accent
    despite sharing the RED code; a bad-status red and the brand red are visually identical
    on purpose (both signal "pay attention here")."""
    def __init__(self, enabled: bool):
        self.RESET = "\033[0m" if enabled else ""
        self.BOLD = "\033[1m" if enabled else ""
        self.GREEN = "\033[32m" if enabled else ""
        self.RED = "\033[31m" if enabled else ""
        self.BRIGHT_RED = "\033[91m" if enabled else ""
        self.YELLOW = "\033[33m" if enabled else ""
        self.CYAN = "\033[36m" if enabled else ""
        self.GRAY = "\033[90m" if enabled else ""
        self.DIM = "\033[2m" if enabled else ""
        # Brand accent used for headings/titles/banner throughout the redesigned UI.
        self.ACCENT = self.BRIGHT_RED


# ---------- pure validation helpers (unit-tested) -------------------------------------------

def parse_gift_gb(raw: str) -> Decimal:
    """Validates an operator-typed gift amount. Never silently defaults -- an explicit "0"
    must parse to Decimal(0), never be treated as 'not provided'."""
    raw = raw.strip()
    try:
        value = Decimal(raw)
    except (InvalidOperation, ValueError):
        raise ValueError(f"not a valid number: {raw!r}")
    if value < 0:
        raise ValueError("gift amount must be >= 0")
    return value


def mask_secret_for_display(secret: str) -> str:
    """Never shows a stored credential in full -- used only for a short confirmation
    display, never logged, never written to any file."""
    if not secret:
        return "(empty)"
    if len(secret) <= 4:
        return "*" * len(secret)
    return secret[:2] + "*" * (len(secret) - 4) + secret[-2:]


def format_remote_version(tag: str) -> str:
    return tag[1:] if tag.startswith("v") else tag


def _version_tuple(v: str) -> tuple:
    parts = []
    for p in v.split("."):
        try:
            parts.append(int(p))
        except ValueError:
            parts.append(0)
    return tuple(parts)


def is_newer_version(latest: str, current: str) -> bool:
    """Semantic comparison, not just string inequality -- a published release can lag behind
    a local dev version (e.g. this exact repo before v1.1.0 was tagged), which must never be
    reported as 'update available'."""
    return _version_tuple(latest) > _version_tuple(current)


def check_for_update(current_version: str = renewal_cli.VERSION, timeout: int = 5) -> dict:
    """Read-only HTTPS GET against the public GitHub API -- no auth, no write, never
    executes anything it downloads. Returns a dict describing the result; never raises."""
    try:
        req = urllib.request.Request(GITHUB_API_LATEST_RELEASE,
                                      headers={"Accept": "application/vnd.github+json"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            import json
            data = json.loads(resp.read().decode())
        latest = format_remote_version(data.get("tag_name", ""))
        return {"ok": True, "current": current_version, "latest": latest,
                "update_available": latest != "" and is_newer_version(latest, current_version),
                "url": data.get("html_url", "")}
    except (urllib.error.URLError, TimeoutError, OSError, ValueError) as e:
        return {"ok": False, "current": current_version, "error": str(e)}


# ---------- status collection (read-only, pure data gathering) ------------------------------

def _systemctl(*args) -> str:
    """List-of-arguments subprocess call ONLY -- never shell=True, never string-interpolated
    unit names (even though unit names here are hardcoded constants, not operator input)."""
    try:
        result = subprocess.run(["systemctl", *args], capture_output=True, text=True, timeout=5)
        return result.stdout.strip() or result.stderr.strip()
    except (OSError, subprocess.SubprocessError) as e:
        return f"(systemctl unavailable: {e})"


def collect_timer_status() -> dict:
    out = {}
    for unit in ("virt-renewal-monitor.timer", "virt-renewal-apply.timer",
                 "virt-renewal-readiness-notifier.timer", "virt-renewal-inventory-sync.timer"):
        enabled = _systemctl("is-enabled", unit)
        active = _systemctl("is-active", unit)
        out[unit] = {"enabled": enabled, "active": active}
    return out


def classify_timer_health(active: str, enabled: str) -> str:
    """ACTIVE / INACTIVE / FAILED / UNKNOWN -- NEVER reports ACTIVE just because the unit
    file exists or is enabled; only systemctl's own reported `active` state counts."""
    if active == "active":
        return "ACTIVE"
    if active == "failed":
        return "FAILED"
    if active in ("inactive", "") and enabled in ("enabled", "disabled", "static"):
        return "INACTIVE"
    return "UNKNOWN"


def collect_dashboard_data(config_dir: str, state_dir: str) -> dict:
    """Pure read-only aggregation -- never writes anything. Returns a plain dict so the
    rendering function (render_dashboard) can be unit-tested without a real terminal."""
    data = {"write_approved": os.path.exists(os.path.join(config_dir, "WRITE_APPROVED"))}
    try:
        cfg = pol.load_policy_config(os.path.join(config_dir, "policy.json"))
        data["auto_renewal_enabled"] = cfg.global_defaults.auto_renewal_enabled
        data["monthly_grant_gb"] = str(cfg.global_defaults.monthly_grant_gb)
        data["policy_ok"] = True
    except Exception as e:
        data["policy_ok"] = False
        data["policy_error"] = str(e)
    try:
        nodes = nodes_mod.load_nodes(os.path.join(config_dir, "nodes.json"))
        data["nodes"] = [n.node_id for n in nodes]
        per_node = {}
        for n in nodes:
            db_path = n.db_path(state_dir)
            if not os.path.exists(db_path):
                per_node[n.node_id] = {"initialized": False}
                continue
            conn = sm.open_db(db_path)
            checkpoint = conn.execute(
                "SELECT last_poll_at FROM monitor_checkpoints WHERE id=1").fetchone()
            ops_total = conn.execute("SELECT COUNT(*) FROM operations").fetchone()[0]
            ops_unresolved = conn.execute(
                "SELECT COUNT(*) FROM operations WHERE status IN ('IN_PROGRESS','UNKNOWN_NEEDS_VERIFICATION')"
            ).fetchone()[0]
            deferred_rows = conn.execute(
                "SELECT vpsid, period_key, retry_count, created_at FROM operations "
                "WHERE status='DEFERRED_LOCKED' ORDER BY created_at DESC"
            ).fetchall()
            expired_rows = conn.execute(
                "SELECT vpsid, period_key FROM operations WHERE status='DEFERRED_EXPIRED_NEEDS_REVIEW'"
            ).fetchall()
            failed_rows = conn.execute(
                "SELECT vpsid, period_key, status FROM operations WHERE status IN "
                "('API_REPORTED_ERROR','UNKNOWN_NEEDS_VERIFICATION') ORDER BY created_at DESC LIMIT 20"
            ).fetchall()
            policy_for_readiness = None
            try:
                policy_for_readiness = pol.load_policy_config(os.path.join(config_dir, "policy.json"))
            except Exception:
                pass
            readiness_buckets = renewal_cli._per_vps_readiness(conn, n.node_id, policy_for_readiness)
            conn.close()
            readiness_counts = {}
            for bucket in readiness_buckets.values():
                readiness_counts[bucket] = readiness_counts.get(bucket, 0) + 1
            per_node[n.node_id] = {
                "initialized": True,
                "last_poll_at": checkpoint[0] if checkpoint else None,
                "operations_total": ops_total,
                "operations_unresolved": ops_unresolved,
                "deferred": deferred_rows,
                "deferred_expired": expired_rows,
                "failed_or_uncertain": failed_rows,
                # v1.10.6: financial-engine readiness, DISTINCT from service/timer health
                # above -- a node can be perfectly healthy at the service level while every
                # VPS is still COLLECTING_BASELINE (normal immediately after a fresh
                # install). Never let a clean service-health view imply renewal is safe.
                "readiness_counts": readiness_counts,
            }
        data["per_node"] = per_node
    except Exception as e:
        data["nodes_error"] = str(e)
    data["timers"] = collect_timer_status()

    # v1.7.0: fleet inventory/analytics + auto-sync health, surfaced prominently on the
    # dashboard itself rather than requiring a separate screen visit.
    try:
        inv_conn = inv.open_db(_inventory_db_path())
        sync_info = inv.last_sync_info(inv_conn, "self")
        sync_state = isync.load_sync_state(state_dir)
        settings = load_dashboard_settings(config_dir)
        records = inv.latest_records(inv_conn, "self")
        freshness = isync.classify_freshness(
            sync_info["captured_at"] if sync_info else None, sync_state["last_attempt_status"],
            settings["refresh_interval_minutes"])
        threshold = Decimal(settings["usage_threshold_percent"])
        fleet = analytics.compute_bandwidth_analytics(records, usage_threshold_percent=threshold)
        data["inventory"] = {
            "sync_info": sync_info, "freshness": freshness,
            "last_attempt_status": sync_state["last_attempt_status"],
            "last_attempt_error": sync_state.get("last_error"),
            "refresh_interval_minutes": settings["refresh_interval_minutes"],
            "fleet": fleet,
        }
    except Exception as e:
        data["inventory_error"] = str(e)

    inv_timer = data["timers"].get("virt-renewal-inventory-sync.timer", {})
    data["inventory_sync_timer_health"] = classify_timer_health(
        inv_timer.get("active", ""), inv_timer.get("enabled", ""))
    return data


def render_dashboard(data: dict, style: Style, display_tz: str = "UTC") -> str:
    lines = [f"{style.BOLD}{style.ACCENT}=== Tixo Renewal Dashboard ==={style.RESET}"]
    if data.get("policy_ok"):
        gift = data["monthly_grant_gb"]
        auto = data["auto_renewal_enabled"]
        auto_color = style.GREEN if auto else style.YELLOW
        lines.append(f"  Monthly gift: {gift} GB")
        lines.append(f"  Auto-renewal: {auto_color}{'ENABLED' if auto else 'disabled'}{style.RESET}")
    else:
        lines.append(f"  {style.RED}Policy config error: {data.get('policy_error')}{style.RESET}")
    wa_color = style.GREEN if data.get("write_approved") else style.DIM
    lines.append(f"  WRITE_APPROVED: {wa_color}{'present' if data.get('write_approved') else 'absent (writes blocked)'}{style.RESET}")
    for node_id, info in data.get("per_node", {}).items():
        lines.append(f"\n  Node '{node_id}':")
        if not info.get("initialized"):
            lines.append(f"    {style.YELLOW}not initialized yet -- run install/dry-run first{style.RESET}")
            continue
        last_poll = info.get("last_poll_at")
        lines.append(f"    Last poll: {format_local_time(last_poll, display_tz) if last_poll else 'never'}")
        lines.append(f"    Operations: {info['operations_total']} total, "
                      f"{info['operations_unresolved']} unresolved")
        counts = info.get("readiness_counts") or {}
        if counts:
            collecting = counts.get("COLLECTING_BASELINE", 0)
            review = counts.get("REVIEW_REQUIRED", 0)
            monitoring = counts.get("MONITORING", 0)
            pending = counts.get("RENEWAL_CANDIDATE_PENDING_REVIEW", 0)
            unlimited = counts.get("MANUAL_ONLY_UNLIMITED", 0)
            review_color = style.RED if review else style.DIM
            lines.append(f"    Financial-engine readiness (distinct from service health "
                         f"above): {style.GREEN}{monitoring} monitoring{style.RESET}, "
                         f"{style.YELLOW}{collecting} collecting baseline{style.RESET}, "
                         f"{review_color}{review} review required{style.RESET}"
                         + (f", {style.YELLOW}{pending} pending renewal confirmation{style.RESET}" if pending else "")
                         + (f", {unlimited} unlimited (excluded)" if unlimited else "")
                         + " -- see 'readiness' for per-VPS detail.")
        deferred = info.get("deferred") or []
        if deferred:
            lines.append(f"    {style.YELLOW}Deferred (backup/restore/migration lock, will "
                          f"retry automatically):{style.RESET}")
            for vpsid, period_key, retry_count, created_at in deferred:
                lines.append(f"      vpsid={vpsid} period={period_key} retries={retry_count} "
                              f"since={format_local_time(created_at, display_tz)}")
        expired = info.get("deferred_expired") or []
        if expired:
            lines.append(f"    {style.RED}Deferred past max age -- needs operator review:{style.RESET}")
            for vpsid, period_key in expired:
                lines.append(f"      vpsid={vpsid} period={period_key}")
        failed = info.get("failed_or_uncertain") or []
        if failed:
            lines.append(f"    {style.RED}Failed/uncertain (never auto-retried):{style.RESET}")
            for vpsid, period_key, status in failed[:5]:
                lines.append(f"      vpsid={vpsid} period={period_key} status={status}")
    lines.append(f"\n  {style.BOLD}Renewal timers:{style.RESET}")
    for unit, status in data.get("timers", {}).items():
        if unit == "virt-renewal-inventory-sync.timer":
            continue  # shown in its own Inventory/Auto-sync section below
        active = status["active"]
        color = style.GREEN if active == "active" else style.DIM
        lines.append(f"    {unit}: enabled={status['enabled']} {color}active={active}{style.RESET}")

    lines.append(f"\n  {style.BOLD}{style.ACCENT}Inventory & Auto-Sync:{style.RESET}")
    inv_data = data.get("inventory")
    if inv_data is None:
        lines.append(f"    {style.RED}unavailable: {data.get('inventory_error')}{style.RESET}")
    else:
        health = data["inventory_sync_timer_health"]
        health_color = {"ACTIVE": style.GREEN, "FAILED": style.RED,
                         "INACTIVE": style.YELLOW, "UNKNOWN": style.GRAY}[health]
        timer_cfg = data["timers"].get("virt-renewal-inventory-sync.timer", {})
        lines.append(f"    Auto-sync timer: {health_color}{health}{style.RESET} "
                     f"(enabled={timer_cfg.get('enabled', '?')})")
        lines.append(f"    Configured interval: {inv_data['refresh_interval_minutes']} min")
        sync_info = inv_data["sync_info"]
        if sync_info:
            lines.append(f"    Last successful sync: {format_local_time(sync_info['captured_at'], display_tz)}")
            total = sync_info.get("authoritative_total")
            count = sync_info["record_count"]
            complete_color = style.GREEN if (total is None or count == total) else style.RED
            lines.append(f"    Coverage: {complete_color}{count}/{total if total is not None else '?'}{style.RESET}  "
                         f"Freshness: {inv_data['freshness']}")
        else:
            lines.append(f"    {style.GRAY}No inventory sync has run yet.{style.RESET}")
        if inv_data["last_attempt_status"] not in (None, "OK"):
            lines.append(f"    {style.RED}Last attempt: {inv_data['last_attempt_status']} "
                         f"-- {inv_data.get('last_attempt_error')}{style.RESET}")
        fleet = inv_data["fleet"]
        lines.append(f"    Current VPS count: {fleet['total_vps']}  "
                     f"Limited: {fleet['limited_vps_count']}  Unlimited: {fleet['unlimited_vps_count']}")
        lines.append(f"    Allocated (limited): {fleet['limited_quota_sum_gb']} GB   "
                     f"Used (limited): {fleet['limited_used_sum_gb']} GB   "
                     f"Remaining: {fleet['limited_remaining_sum_gb']} GB")
        lines.append(f"    Used (unlimited): {fleet['unlimited_used_sum_gb']} GB   "
                     f"Used (entire fleet): {fleet['total_used_all_vps_gb']} GB   "
                     f"{style.GRAY}-- quota allocation, not sold/billed bandwidth{style.RESET}")
    return "\n".join(lines)


def render_progress_bar(percent, width: int = 20, style: Style = None) -> str:
    style = style or Style(enabled=False)
    if percent == hostinfo.UNAVAILABLE or percent is None:
        return "[" + "?" * width + "] n/a"
    try:
        pct = max(0.0, min(100.0, float(percent)))
    except (TypeError, ValueError):
        return "[" + "?" * width + "] n/a"
    filled = int(round(width * pct / 100))
    color = style.RED if pct >= 90 else (style.YELLOW if pct >= 70 else style.GREEN)
    bar = color + "#" * filled + style.RESET + "-" * (width - filled)
    return f"[{bar}] {pct:.1f}%"


# v1.9.0: the actual formatting logic now lives in traffic_format.py, the ONE module both
# the CLI and the Web Control Center import -- these names stay as aliases (never removed)
# so every existing call site and test in this file keeps working unchanged.
import traffic_format as _tf

_format_bytes_human = _tf.format_bytes
_BIT_RATE_UNITS = _tf._BIT_RATE_UNITS
_BYTE_RATE_UNITS = _tf._BYTE_RATE_UNITS
_scale_rate_human = _tf._scale_rate_human
_format_bits_per_sec_human = _tf.format_bits_per_second
_format_bytes_per_sec_human = _tf.format_bytes_per_second
_format_dual_speed_human = _tf.format_dual_rate


def _format_uptime_human(seconds) -> str:
    try:
        seconds = float(seconds)
    except (TypeError, ValueError):
        return str(seconds)
    days, rem = divmod(int(seconds), 86400)
    hours, rem = divmod(rem, 3600)
    minutes, _ = divmod(rem, 60)
    parts = []
    if days:
        parts.append(f"{days}d")
    if hours or days:
        parts.append(f"{hours}h")
    parts.append(f"{minutes}m")
    return " ".join(parts)


def _dedupe_temperature_pairs(zones: list[dict]) -> list[tuple]:
    """Multiple thermal zones sharing the same generic 'type' (e.g. two zones both reporting
    a plain acpi label) previously rendered as confusing duplicate-looking entries. Appends
    a disambiguating index only when a type string actually repeats. Returns (label, celsius)
    pairs (label never includes the value itself) so a caller can color-code by temperature."""
    from collections import Counter
    type_counts = Counter(z["type"] for z in zones)
    seen = Counter()
    pairs = []
    for z in zones:
        t = z["type"]
        if type_counts[t] > 1:
            seen[t] += 1
            pairs.append((f"{t} #{seen[t]}=", z["celsius"]))
        else:
            pairs.append((f"{t}=", z["celsius"]))
    return pairs


def _dedupe_temperature_labels(zones: list[dict]) -> list[str]:
    """Backward-compatible plain-string form of _dedupe_temperature_pairs (no coloring)."""
    return [f"{label}{celsius}°C" for label, celsius in _dedupe_temperature_pairs(zones)]


def _section(style, title) -> str:
    return f"{style.BOLD}{style.ACCENT}{title}{style.RESET}"


def default_shown_interfaces(interfaces: list[dict]) -> list[dict]:
    """The MAIN/default interface view (v1.9.0): hides known-virtual (per-VM) interfaces AND
    interfaces that are neither virtual nor carry any usable information (state/IP/counters
    all unavailable). On a Virtualizor host with dozens of per-VM virtual interfaces, this is
    what naturally narrows the list down to just the genuinely important physical NIC(s) and
    real bridge(s) (e.g. ens1f1 + viifbr0) -- driven entirely by actual interface
    classification/configuration (hostinfo.is_virtual_interface / is_uninformative), never by
    a hardcoded interface name, so this stays correct if interface names differ on another
    host. Shared by render_host_info's NETWORK section and the option-4 interfaces explorer
    (action_system_info_advanced) so the two screens can never disagree on what "Main" means."""
    return [i for i in interfaces if not i.get("is_virtual") and not i.get("is_uninformative")]


def _format_interface_line(iface: dict, style: Style, tag: str = "") -> str:
    """One interface's display line -- single source of truth shared by render_host_info's
    NETWORK section and the option-4 interfaces explorer, so RX/TX formatting and
    unavailable-handling can never drift between the two screens."""
    rx, tx = iface.get("rx_bytes"), iface.get("tx_bytes")
    rx_str = f"Download (RX) {_format_bytes_human(rx)}" if isinstance(rx, int) else "Download (RX) unavailable"
    tx_str = f"Upload (TX) {_format_bytes_human(tx)}" if isinstance(tx, int) else "Upload (TX) unavailable"
    tag_str = f" {style.GRAY}[{tag}]{style.RESET}" if tag else ""
    return f"  {iface['name']}: {iface['state']}, {iface['ipv4']} ({rx_str}, {tx_str}){tag_str}"


def render_host_info(info: dict, style: Style, show_virtual_interfaces: bool = False,
                      category_filter: str = None, search_term: str = None) -> str:
    """Grouped into OS / CPU / Memory+swap / Storage / Network / Timezone -- each its own
    compact section rather than one wall of text. Virtual interfaces (one per running VM on
    a busy hypervisor -- previously flooding this screen with dozens of entries) are hidden
    by default; pass show_virtual_interfaces=True (wired to a dedicated menu action) to see
    them."""
    os_info = info["os"]
    cpu = info["cpu"]
    mem = info["memory"]
    usage = info["usage"]
    up = info["uptime"]
    temp = info["temperature"]

    lines = [_section(style, "OPERATING SYSTEM")]
    lines.append(f"  {os_info['hostname']}  --  {os_info['distribution']}")
    lines.append(f"  Kernel {os_info['kernel']} ({os_info['architecture']})")
    lines.append(f"  Uptime: {_format_uptime_human(up['uptime_seconds'])}   "
                 f"Load: {up['load_average'].get('1m')} / {up['load_average'].get('5m')} / "
                 f"{up['load_average'].get('15m')} (1m/5m/15m)")

    lines.append("")
    lines.append(_section(style, "CPU"))
    lines.append(f"  {cpu['vendor']} -- {cpu['model']}")
    lines.append(f"  {cpu['physical_cores']} physical cores, {cpu['logical_cpus']} logical "
                 f"CPUs, {cpu['threads_per_core']} threads/core")

    lines.append("")
    lines.append(_section(style, "MEMORY & SWAP"))
    lines.append(f"  RAM:  {mem['available_mb']} MB available of {mem['total_mb']} MB "
                 f"{render_progress_bar(usage['memory_percent'], style=style)}")
    lines.append(f"  Swap: {mem['swap_free_mb']} MB free of {mem['swap_total_mb']} MB")

    lines.append("")
    lines.append(_section(style, "STORAGE"))
    for d in info["disks"]:
        lines.append(f"  {d['mount_point']}: {d['used_gb']}/{d['total_gb']} GB used "
                     f"{render_progress_bar(d['percent_used'], style=style)}")

    lines.append("")
    lines.append(_section(style, "TEMPERATURE"))
    if temp["available"]:
        # v1.11.0: hardware-aware, configurable warning threshold -- real production
        # observation (IR1 73/76C, IR2 93/90C). Never acts on this (no governor/fan/BIOS
        # changes); a hot package is a physical-infrastructure matter for separate, manual
        # intervention. Default threshold is conservative (most server-grade Xeon/EPYC
        # packages are rated well above this before actual throttling); callers needing a
        # different threshold for their specific hardware pass one via render_host_info's
        # CPU_TEMP_WARNING_CELSIUS module constant.
        zone_descriptions = []
        for label, celsius in _dedupe_temperature_pairs(temp["zones"]):
            color = style.RED if celsius >= CPU_TEMP_WARNING_CELSIUS else style.GREEN
            zone_descriptions.append(f"{label}{color}{celsius}°C{style.RESET}")
        lines.append("  " + ", ".join(zone_descriptions))
    else:
        lines.append(f"  {style.GRAY}unavailable ({temp['reason']}){style.RESET}")

    throttle = info.get("thermal_throttling")
    if throttle and throttle.get("available"):
        lines.append("")
        lines.append(_section(style, "THERMAL THROTTLING"))
        for package_id, data in sorted(throttle["packages"].items()):
            if data["increased_since_last_check"] is True:
                status = f"{style.RED}THROTTLING NOW (+{data['delta']} since last check){style.RESET}"
            elif data["cumulative_count"] > 0:
                status = f"{style.YELLOW}historical ({data['cumulative_count']} total, " \
                          f"not increasing right now){style.RESET}"
            else:
                status = f"{style.GREEN}none{style.RESET}"
            lines.append(f"  package {package_id}: {status}")

    lines.append("")
    all_ifaces = info["network_interfaces"]
    # Default view: hide known-virtual (per-VM) interfaces AND interfaces that are neither
    # virtual nor carry any usable information (state/IP/counters all unavailable) -- an
    # unfamiliar-but-genuinely-informative interface is NEVER hidden just because its name
    # looks unusual, only because it has nothing to show.
    default_shown = default_shown_interfaces(all_ifaces)
    hidden_count = len(all_ifaces) - len(default_shown)
    lines.append(_section(style, "NETWORK"))
    shown = all_ifaces if show_virtual_interfaces else default_shown
    if show_virtual_interfaces and (category_filter or search_term):
        shown = hostinfo.filter_interfaces(shown, category=category_filter, search=search_term)
        filter_desc = ", ".join(x for x in (
            f"category={category_filter}" if category_filter and category_filter != "all" else None,
            f"search='{search_term}'" if search_term else None) if x)
        lines.append(f"  {style.GRAY}(filtered: {filter_desc}){style.RESET}")
    if not shown:
        lines.append(f"  {style.GRAY}(no interfaces to show){style.RESET}")
    for iface in shown:
        if show_virtual_interfaces:
            tag = hostinfo.classify_interface_category(iface["name"])
        else:
            tag = "virtual" if iface.get("is_virtual") else ""
        lines.append(_format_interface_line(iface, style, tag=tag))
    if not show_virtual_interfaces and hidden_count:
        lines.append(f"  {style.GRAY}... {hidden_count} interface(s) hidden (virtual or "
                     f"uninformative) -- see 'Show all network interfaces (advanced)'{style.RESET}")

    lines.append("")
    lines.append(_section(style, "TIMEZONE"))
    lines.append(f"  Host system timezone: {info['host_timezone']}")

    host_time_snapshot = info.get("host_time_snapshot")
    if host_time_snapshot:
        lines.append("")
        lines.append(_section(style, "SERVER TIME & UPTIME"))
        lines.append(f"  Current local time: {host_time_snapshot['current_local']} "
                      f"({host_time_snapshot['display_timezone']})")
        lines.append(f"  Uptime: {host_time_snapshot['uptime_human']}")
        lines.append(f"  Last boot: {host_time_snapshot['boot_time_local']}")
        lines.append(f"  Boot ID: {host_time_snapshot['boot_id']}")
        if host_time_snapshot.get("network_configured"):
            lines.append(f"  Monitoring activation: {host_time_snapshot['monitoring_activation_local']}")
            lines.append(f"  Monitoring elapsed: {host_time_snapshot['monitoring_elapsed_human']}")
            lines.append(f"  Last persistent sample: {host_time_snapshot['last_persistent_sample_local']}")
            discontinuity = host_time_snapshot.get("data_coverage_discontinuity")
            gap = host_time_snapshot.get("data_coverage_gap_seconds")
            if discontinuity:
                lines.append(f"  {style.YELLOW}Data coverage: discontinuity ({discontinuity}) at "
                              f"last sample{style.RESET}")
            elif gap:
                lines.append(f"  Data coverage: OK (last gap {gap:.0f}s)")
    return "\n".join(lines)


def render_virtualizor_info(v_info: dict, style: Style) -> str:
    lines = [f"{style.BOLD}{style.ACCENT}=== Virtualizor ==={style.RESET}"]
    installed = v_info["installed"]
    color = style.GREEN if installed else style.RED
    lines.append(f"  Installed: {color}{installed}{style.RESET}  Version: {v_info['version']}")
    techs = v_info["virtualization_technologies"]
    lines.append(f"  Virtualization technologies detected: {', '.join(techs) if techs else '(none detected)'}")
    api = v_info.get("api")
    if api:
        if api["ok"]:
            lines.append(f"  API: {style.GREEN}reachable{style.RESET} ({api['latency_ms']} ms)")
        else:
            lines.append(f"  API: {style.RED}error{style.RESET} ({api['error']})")
    return "\n".join(lines)


def render_analytics_summary(result: dict, style: Style) -> str:
    lines = [f"{style.BOLD}{style.ACCENT}=== Bandwidth Analytics ==={style.RESET}"]
    lines.append(f"  Total VPS: {result['total_vps']}  Limited: {result['limited_vps_count']}  "
                 f"Unlimited: {result['unlimited_vps_count']}  Unknown quota: {result['unknown_quota_vps_count']}")
    lines.append(f"  Status: running={result['running_count']} stopped={result['stopped_count']} "
                 f"suspended={result['suspended_count']} unknown={result['unknown_status_count']}")
    lines.append(f"  Limited fleet: {result['limited_used_sum_gb']} / {result['limited_quota_sum_gb']} GB used "
                 f"(coverage {result['limited_used_sum_coverage']}), "
                 f"{result['limited_remaining_sum_gb']} GB remaining")
    lines.append(f"  Unlimited fleet actual usage: {result['unlimited_used_sum_gb']} GB "
                 f"(coverage {result['unlimited_used_sum_coverage']})")
    lines.append(f"  Entire fleet total USED: {result['total_used_all_vps_gb']} GB "
                 f"(coverage {result['total_used_all_vps_coverage']}) "
                 f"{style.GRAY}-- quota allocation, not sold/billed bandwidth{style.RESET}")
    if result.get("vps_near_threshold"):
        lines.append(f"  {style.YELLOW}Near usage threshold: {result['vps_near_threshold']}{style.RESET}")
    if result["vps_over_threshold"]:
        lines.append(f"  {style.RED}Over usage threshold: {result['vps_over_threshold']}{style.RESET}")
    if result.get("vps_over_limit"):
        lines.append(f"  {style.BOLD}{style.RED}Over 100% of quota: {result['vps_over_limit']}{style.RESET}")
    if result["top_consumers"]:
        lines.append("  Top consumers: " + ", ".join(
            f"vpsid={c['vpsid']} ({c['used_gb']} GB)" for c in result["top_consumers"][:5]))
    return "\n".join(lines)


def paginate(records: list, page: int = 1, page_size: int = 20):
    total_pages = max(1, (len(records) + page_size - 1) // page_size)
    page = max(1, min(page, total_pages))
    start = (page - 1) * page_size
    return records[start:start + page_size], page, total_pages


def filter_and_sort_vps(records: list[dict], search: str = None, status_filter: str = None,
                         sort_by: str = "vpsid") -> list[dict]:
    out = records
    if search:
        s = search.lower()
        out = [r for r in out if s in str(r.get("vpsid", "")).lower()
               or s in str(r.get("hostname", "")).lower()
               or s in str(r.get("ip_primary", "")).lower()]
    if status_filter:
        out = [r for r in out if str(r.get("runtime_status", "")).lower() == status_filter.lower()]

    numeric_fields = ("vpsid", "quota_gb", "used_gb")
    def sort_key(r):
        value = r.get(sort_by)
        if sort_by in numeric_fields:
            try:
                return (0, Decimal(str(value)))
            except Exception:
                return (1, Decimal(0))  # unparseable values sort after valid numeric ones
        return (0, str(value or ""))
    try:
        out = sorted(out, key=sort_key)
    except TypeError:
        pass
    return out


def _status_color(status, style: Style) -> str:
    s = str(status).lower()
    if s == "suspended":
        return style.RED
    if s == "running":
        return style.GREEN
    if s == "stopped":
        return style.YELLOW
    return style.GRAY  # "unavailable"/"unknown" and anything unrecognized


def _char_display_width(ch: str) -> int:
    """Approximates terminal column width for one character -- wide/fullwidth East Asian
    characters occupy two terminal columns, everything else (including combining marks,
    treated as zero-ish width by most real terminals but approximated as 1 here since a
    true zero-width table is rare in a hostname) occupies one. Stdlib has no `wcwidth`;
    this is the standard good-enough approximation used when one isn't available."""
    import unicodedata
    return 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1


import re as _re_module
_ANSI_ESCAPE_RE = _re_module.compile(r"\x1b\[[0-9;]*m")


def _display_width(s: str) -> int:
    return sum(_char_display_width(c) for c in s)


def _truncate_display(s: str, max_width: int) -> str:
    """Truncates to fit `max_width` terminal columns, appending an ellipsis ONLY when
    truncation actually occurred -- a string that already fits is returned unchanged."""
    if _display_width(s) <= max_width:
        return s
    if max_width <= 0:
        return ""
    if max_width == 1:
        return "…"
    budget = max_width - 1  # reserve one column for the ellipsis itself
    out = []
    width = 0
    for ch in s:
        w = _char_display_width(ch)
        if width + w > budget:
            break
        out.append(ch)
        width += w
    return "".join(out) + "…"


def _pad_display(s: str, width: int, align: str = "<") -> str:
    """Pads `s` to `width` TERMINAL COLUMNS (not Python character count), so a string
    containing wide characters doesn't throw off column alignment the way plain
    `f'{s:<{width}}'` would."""
    pad = max(0, width - _display_width(s))
    return (" " * pad + s) if align == ">" else (s + " " * pad)


def _vps_usage_fraction(record: dict):
    """Returns (is_unlimited, percent_or_None) -- shared by every table tier so the
    unlimited/zero-usage distinction is computed exactly once, consistently."""
    quota, used = record.get("quota_gb"), record.get("used_gb")
    try:
        is_unlimited = Decimal(str(quota)) <= 0
    except Exception:
        is_unlimited = False
    try:
        pct = (Decimal(str(used)) / Decimal(str(quota))) * 100 if not is_unlimited else None
    except Exception:
        pct = None
    return is_unlimited, pct


def _format_gb_display(value) -> str:
    """'X.XX GB', or 'unavailable' for missing/unparseable values -- never a bare raw
    number with no unit (matching this project's never-show-a-bare-number traffic-unit
    discipline, see traffic_format.py for the Web side of the same rule)."""
    try:
        return f"{Decimal(str(value)):.2f} GB"
    except Exception:
        return "unavailable"


def _format_short_created_date(created_epoch, tz_name: str) -> str:
    """Compact, date-only (no time) rendering for the inventory LIST's optional 'Created'
    column -- Gregorian or Jalali per the SAME Tehran-switch convention format_local_time
    already uses, just without the time-of-day portion (there's no room for it in a table
    column). Returns 'unknown' honestly, never a fabricated date, when no verified
    creation epoch is available for this VPS yet (e.g. inventory-synced but never polled
    by the monitor)."""
    if created_epoch is None:
        return "unknown"
    try:
        from zoneinfo import ZoneInfo
        dt = datetime.fromtimestamp(created_epoch, tz=timezone.utc).astimezone(ZoneInfo(tz_name))
        if tz_name == "Asia/Tehran":
            import jalali
            return jalali.format_jalali_date(dt)
        return dt.strftime("%Y-%m-%d")
    except Exception:
        return "unknown"


def render_vps_table(records: list[dict], style: Style, display_tz: str = "UTC") -> str:
    """Adapts to the terminal width across three tiers -- wide (>=100 cols): the full
    VPS ID / Name / IP / Status / Used / Limit / Usage %% column set from the spec, in that
    exact order; medium (70-99): VPS ID / Name / Status / Used / Limit / Usage %%, IP
    intelligently dropped first since it's the least decision-relevant column at a glance;
    narrow (<70): VPS ID / Name / Usage %% only. Never overflows horizontally, never changes
    the underlying quota/used data (full values remain in render_vps_detail). Long names are
    truncated with a single ellipsis character, display-width-aware so CJK/wide characters
    don't silently break column alignment. Progress bars stay compact (<=8 cells) -- this is
    a dense inventory table, not a dashboard widget."""
    if not records:
        return f"  {style.GRAY}(no VPS records -- run an inventory sync first){style.RESET}"
    try:
        import shutil
        term_width = shutil.get_terminal_size(fallback=(100, 24)).columns
    except Exception:
        term_width = 100

    if term_width >= 100:
        tier = "wide"
    elif term_width >= 70:
        tier = "medium"
    else:
        tier = "narrow"

    lines = []

    if tier == "wide":
        name_w, ip_w, used_w, limit_w = 20, 15, 10, 10
        # v1.10.13: an EXTRA-wide terminal (>=120 cols) also shows a 'Created' column --
        # deliberately NOT part of the base wide tier (100-119 cols) so the existing,
        # already-tested column set/widths never shift for anyone at exactly 100 cols.
        # Honors 'unknown' honestly (never fabricated) via
        # _format_short_created_date/record['verified_created_epoch'], which the caller
        # (action_inventory_view) populates from shadow_monitor's identities table --
        # never a second, parallel source of truth for creation dates.
        show_created = term_width >= 120
        created_w = 11
        header = (f"  {_pad_display('VPS ID', 7, '>')}  {_pad_display('Name', name_w)}  "
                  f"{_pad_display('IP', ip_w)}  {_pad_display('Status', 10)}  "
                  f"{_pad_display('Used', used_w, '>')}  {_pad_display('Limit', limit_w, '>')}  Usage %"
                  + (f"  {_pad_display('Created', created_w)}" if show_created else ""))
        lines.append(style.BOLD + style.ACCENT + header + style.RESET)
        for r in records:
            is_unlimited, pct = _vps_usage_fraction(r)
            if is_unlimited:
                usage_display = "UNLIMITED"
            elif pct is None:
                usage_display = "?"
            else:
                usage_display = render_progress_bar(float(pct), width=8, style=style)
            runtime_status = r.get("runtime_status", "unavailable")
            color = _status_color(runtime_status, style)
            ip = _truncate_display(str(r.get("ip_primary", "unavailable")), ip_w)
            name = _truncate_display(str(r.get("hostname")), name_w)
            limit_display = "UNLIMITED" if is_unlimited else _format_gb_display(r.get("quota_gb"))
            created_suffix = ""
            if show_created:
                # usage_display's own rendered width varies (progress-bar percentage is
                # 4-6 chars depending on digit count, "UNLIMITED" is 9, "?" is 1) AND may
                # contain embedded ANSI color codes (render_progress_bar colors the bar
                # itself) -- _pad_display/_display_width count escape-sequence bytes as
                # visible characters, so padding the already-colored string directly
                # would under-pad and misalign. Strip ANSI before measuring, pad the
                # plain width, then append the (still-colored) string plus the needed
                # spaces -- never alters the colored content itself, only the trailing
                # whitespace. This drift was invisible before: Usage % used to be the
                # last column with nothing after it to misalign against.
                created_display = _format_short_created_date(r.get("verified_created_epoch"), display_tz)
                created_suffix = f"  {_pad_display(created_display, created_w)}"
                plain_usage = _ANSI_ESCAPE_RE.sub("", usage_display)
                usage_display = usage_display + " " * max(0, 17 - _display_width(plain_usage))
            lines.append(
                f"  {_pad_display(str(r['vpsid']), 7, '>')}  {_pad_display(name, name_w)}  "
                f"{_pad_display(ip, ip_w)}  "
                f"{color}{_pad_display(_truncate_display(str(runtime_status), 10), 10)}{style.RESET}  "
                f"{_pad_display(_format_gb_display(r.get('used_gb')), used_w, '>')}  "
                f"{_pad_display(limit_display, limit_w, '>')}  {usage_display}{created_suffix}")

    elif tier == "medium":
        name_w, used_w, limit_w = 16, 10, 10
        header = (f"  {_pad_display('VPS ID', 6, '>')}  {_pad_display('Name', name_w)}  "
                  f"{_pad_display('Status', 9)}  {_pad_display('Used', used_w, '>')}  "
                  f"{_pad_display('Limit', limit_w, '>')}  Usage %")
        lines.append(style.BOLD + style.ACCENT + header + style.RESET)
        for r in records:
            is_unlimited, pct = _vps_usage_fraction(r)
            limit_display = "UNLIMITED" if is_unlimited else _format_gb_display(r.get("quota_gb"))
            pct_display = "--" if is_unlimited else (f"{float(pct):.0f}%" if pct is not None else "?")
            runtime_status = r.get("runtime_status", "unavailable")
            color = _status_color(runtime_status, style)
            name = _truncate_display(str(r.get("hostname")), name_w)
            lines.append(
                f"  {_pad_display(str(r['vpsid']), 6, '>')}  {_pad_display(name, name_w)}  "
                f"{color}{_pad_display(_truncate_display(str(runtime_status), 9), 9)}{style.RESET}  "
                f"{_pad_display(_format_gb_display(r.get('used_gb')), used_w, '>')}  "
                f"{_pad_display(limit_display, limit_w, '>')}  {pct_display}")

    else:  # narrow
        name_w = 12
        header = f"  {_pad_display('VPS ID', 5, '>')}  {_pad_display('Name', name_w)}  Usage %"
        lines.append(style.BOLD + style.ACCENT + header + style.RESET)
        for r in records:
            is_unlimited, pct = _vps_usage_fraction(r)
            usage_display = "UNLIM" if is_unlimited else (f"{float(pct):.0f}%" if pct is not None else "?")
            name = _truncate_display(str(r.get("hostname")), name_w)
            lines.append(f"  {_pad_display(str(r['vpsid']), 5, '>')}  "
                         f"{_pad_display(name, name_w)}  {usage_display}")

    return "\n".join(lines)


def _next_anniversary_from_epoch(anchor_epoch: int, now: datetime = None) -> datetime:
    """Same calendar arithmetic as shadow_monitor.next_anniversary_report, but
    parameterized by the already-RESOLVED billing anchor epoch, not the raw verified
    creation epoch directly -- the two differ whenever an operator has configured an
    EXPLICIT per-host/per-VPS billing_anchor override (policy.py's billing_anchor_epoch
    already resolves this correctly; this must never silently fall back to using creation
    date alone, or the inventory screen would show a renewal date inconsistent with what
    the real engine actually uses)."""
    anchor_dt = datetime.fromtimestamp(anchor_epoch, tz=timezone.utc)
    now = now or datetime.now(timezone.utc)
    year, month = now.year, now.month
    import calendar as _cal
    day = min(anchor_dt.day, _cal.monthrange(year, month)[1])
    candidate = datetime(year, month, day, anchor_dt.hour, anchor_dt.minute, tzinfo=timezone.utc)
    if candidate <= now:
        month += 1
        if month > 12:
            month, year = 1, year + 1
        day = min(anchor_dt.day, _cal.monthrange(year, month)[1])
        candidate = datetime(year, month, day, anchor_dt.hour, anchor_dt.minute, tzinfo=timezone.utc)
    return candidate


def _vps_renewal_detail_info(node_id: str, vpsid: int) -> dict:
    """Read-only enrichment for render_vps_detail: verified creation date, resolved
    billing-cycle anchor, next expected renewal date, and renewal eligibility state --
    reusing the EXACT SAME underlying data and classification logic `readiness`/`dry-run`
    already use (shadow_monitor's identities table, policy.resolve_policy,
    renewal_cli._per_vps_readiness), never a second, parallel computation that could
    silently drift out of sync with what the real engine actually does. Every field stays
    None/'UNKNOWN' -- never fabricated -- if the underlying data doesn't exist yet (e.g. a
    VPS inventory-synced but never seen by the monitor poll, which tracks identity
    separately from inventory)."""
    info = {"verified_created_epoch": None, "billing_anchor_epoch": None,
            "next_expected_renewal": None, "renewal_state": "UNKNOWN (never polled by the monitor)"}
    try:
        db_path = os.path.join(renewal_cli.STATE_DIR, f"{node_id}.sqlite3")
        if not os.path.exists(db_path):
            return info
        conn = sm.open_db(db_path)
        try:
            row = conn.execute("SELECT created_epoch FROM identities WHERE vpsid=?", (vpsid,)).fetchone()
            if row is None:
                return info
            info["verified_created_epoch"] = row[0]

            policy_config = None
            try:
                policy_config = pol.load_policy_config(renewal_cli._policy_config_path())
            except Exception:
                pass
            if policy_config is None:
                return info
            import policy_integration as pi
            resolved = pol.resolve_policy(policy_config, node_id, vpsid)
            anchor = pi.billing_anchor_epoch(resolved, row[0])
            info["billing_anchor_epoch"] = anchor
            if anchor is not None:
                info["next_expected_renewal"] = _next_anniversary_from_epoch(anchor).isoformat()
            buckets = renewal_cli._per_vps_readiness(conn, node_id, policy_config)
            info["renewal_state"] = buckets.get(vpsid, "UNKNOWN")
        finally:
            conn.close()
    except Exception:
        pass  # a display enrichment must never crash the inventory screen
    return info


def render_vps_detail(record: dict, style: Style, node_id: str = "self") -> str:
    """STATUS FIELDS ARE DELIBERATELY SPLIT (v1.7.2) into three distinct concepts, per the
    real-world confusion this is designed to avoid: Runtime Status (is the VM actually
    powered on right now -- from virtualizor_info.fetch_vs_status_bulk's authoritative bulk
    call), Billing Suspended (an administrative flag, unrelated to power state -- a VM can
    be running while billing-suspended, or vice versa), and Network Suspended (Virtualizor
    may cut network access for a specific reason, e.g. a bandwidth overage, while the VM
    process itself keeps running)."""
    lines = [f"{style.BOLD}{style.ACCENT}VPS {record['vpsid']} detail{style.RESET}"]
    runtime_status = record.get("runtime_status", "unavailable")
    color = _status_color(runtime_status, style)
    lines.append(f"  Hostname:       {record.get('hostname')}")
    lines.append(f"  Runtime Status: {color}{runtime_status}{style.RESET}")
    billing_suspended = "yes" if str(record.get("status")).lower() == "suspended" else "no"
    lines.append(f"  Billing Suspended: {billing_suspended}")
    network_reason = record.get("network_suspended_reason")
    if network_reason:
        lines.append(f"  {style.YELLOW}Network Suspended: yes (reason: {network_reason}){style.RESET}")
    else:
        lines.append(f"  Network Suspended: no")
    lines.append(f"  Quota:          {record.get('quota_gb')} GB")
    lines.append(f"  Used:           {record.get('used_gb')} GB")
    is_unlimited, pct = _vps_usage_fraction(record)
    if is_unlimited:
        lines.append(f"  Remaining:      UNLIMITED")
        lines.append(f"  Usage %:        -- (unlimited)")
    else:
        try:
            remaining = max(Decimal(0), Decimal(str(record.get("quota_gb"))) - Decimal(str(record.get("used_gb"))))
            lines.append(f"  Remaining:      {remaining} GB")
        except Exception:
            lines.append(f"  Remaining:      unknown")
        lines.append(f"  Usage %:        {f'{float(pct):.1f}%' if pct is not None else 'unknown'}")
    lines.append(f"  RAM:            {record.get('ram_mb')} MB")
    lines.append(f"  Cores:          {record.get('cores')}")
    lines.append(f"  Disk:           {record.get('disk_gb')} GB")
    lines.append(f"  Virtualization: {record.get('virtualization')}")
    lines.append(f"  Locked:         {record.get('locked')}")
    lines.append(f"  Node (serid):   {record.get('node_serid')}")
    lines.append(f"  Primary IP:     {record.get('ip_primary')}")
    lines.append(f"  IP count:       {record.get('ip_count')}")
    ip_list = record.get("ip_list")
    if isinstance(ip_list, list) and ip_list:
        lines.append(f"  All assigned IPs: {', '.join(str(ip) for ip in ip_list)}")

    # v1.10.13: VPS creation date / billing-cycle / renewal info -- deliberately a SEPARATE
    # section, never merged with the fields above, because creation date, bandwidth
    # renewal date, and commercial service expiration date are three genuinely different
    # concepts this project must never conflate (Virtualizor exposes no reliable
    # "commercial expiration" field this project can read at all -- that's reported
    # honestly as unavailable, never guessed from the renewal anchor).
    lines.append("")
    lines.append(f"{style.BOLD}{style.ACCENT}  Bandwidth renewal{style.RESET}")
    renewal_info = _vps_renewal_detail_info(node_id, record["vpsid"])
    tz_name = load_display_tz(renewal_cli.CONFIG_DIR)
    created_epoch = renewal_info["verified_created_epoch"]
    if created_epoch is None:
        lines.append(f"  Creation date (verified): {style.GRAY}unknown -- this VPS has not "
                      f"yet been observed by the monitor{style.RESET}")
    else:
        created_iso = datetime.fromtimestamp(created_epoch, tz=timezone.utc).isoformat()
        lines.append(f"  Creation date (verified): {format_local_time(created_iso, tz_name)}")
    anchor_epoch = renewal_info["billing_anchor_epoch"]
    if anchor_epoch is not None:
        anchor_iso = datetime.fromtimestamp(anchor_epoch, tz=timezone.utc).isoformat()
        same_as_creation = anchor_epoch == created_epoch
        lines.append(f"  Billing-cycle anchor:     {format_local_time(anchor_iso, tz_name)}"
                      + ("" if same_as_creation else "  (explicit override, differs from creation date)"))
    else:
        lines.append(f"  Billing-cycle anchor:     {style.GRAY}unknown{style.RESET}")
    next_renewal = renewal_info["next_expected_renewal"]
    if next_renewal is not None:
        lines.append(f"  Next expected renewal:    {format_local_time(next_renewal, tz_name)}")
    else:
        lines.append(f"  Next expected renewal:    {style.GRAY}unknown -- no verified anchor "
                      f"to compute it from yet{style.RESET}")
    lines.append(f"  Renewal state:            {renewal_info['renewal_state']}")
    lines.append(f"  {style.GRAY}Commercial service expiration date: not available -- "
                  f"Virtualizor's API does not expose this to this project; never inferred "
                  f"from the renewal anchor.{style.RESET}")
    return "\n".join(lines)


def render_hostnet_panel(interface: str, cumulative: dict, live_rate: dict,
                          recent_sample: dict, style: Style, display_tz: str = "UTC",
                          kernel_counter: dict = None) -> str:
    """HOST NETWORK -- <interface> panel per the spec layout. `cumulative`/`recent_sample`
    may be None (never sampled yet); `live_rate` may be None (fewer than 2 samples, or the
    most recent pair spans a discontinuity) -- both cases rendered honestly, never
    fabricated as zero."""
    lines = [f"{style.BOLD}{style.ACCENT}HOST NETWORK -- {interface}{style.RESET}"]
    if cumulative is None:
        lines.append(f"  {style.GRAY}No samples recorded yet for this interface.{style.RESET}")
        return "\n".join(lines)

    rx_total = cumulative["cumulative_rx_bytes"]
    tx_total = cumulative["cumulative_tx_bytes"]
    lines.append(f"  Host Download (RX) Total: {_format_bytes_human(rx_total)}")
    lines.append(f"  Host Upload (TX) Total:   {_format_bytes_human(tx_total)}")
    lines.append(f"  Host Total Traffic:       {_format_bytes_human(rx_total + tx_total)}")
    lines.append("")
    if live_rate is None:
        lines.append(f"  Persistent Download (RX) Speed: {style.GRAY}unavailable{style.RESET}")
        lines.append(f"  Persistent Upload (TX) Speed:   {style.GRAY}unavailable{style.RESET}")
        lines.append(f"  Persistent Combined Speed:      {style.GRAY}unavailable{style.RESET}")
    else:
        rx_bps, tx_bps = live_rate["rx_bytes_per_sec"], live_rate["tx_bytes_per_sec"]
        combined_bps = rx_bps + tx_bps
        for label, value in (("Persistent Download (RX) Speed", rx_bps),
                              ("Persistent Upload (TX) Speed", tx_bps),
                              ("Persistent Combined Speed", combined_bps)):
            bit_str, byte_str = _format_dual_speed_human(value)
            lines.append(f"  {label}:")
            lines.append(f"      {style.BOLD}{bit_str}{style.RESET}")
            lines.append(f"      {byte_str}")
        lines.append(f"  {style.GRAY}(computed from the 5-minute persistent sampler, not live){style.RESET}")
    lines.append("")
    if recent_sample:
        lines.append(f"  Last Sample:        {format_local_time(recent_sample['sampled_at'], display_tz)}")
    if cumulative.get("first_sample_at"):
        lines.append(f"  Monitoring Coverage: since {format_local_time(cumulative['first_sample_at'], display_tz)}")
    if recent_sample and recent_sample.get("discontinuity_type") == hostnet.DISCONTINUITY_REBOOT:
        lines.append(f"  {style.YELLOW}Last Reboot:         detected at {format_local_time(recent_sample['sampled_at'], display_tz)}{style.RESET}")
    gap = recent_sample.get("gap_seconds") if recent_sample else None
    if recent_sample and recent_sample.get("discontinuity_type"):
        lines.append(f"  {style.YELLOW}Data Quality: discontinuity ({recent_sample['discontinuity_type']}) "
                     f"at last sample -- some traffic in this gap is not observable, never invented.{style.RESET}")
    elif gap and gap > 0:
        lines.append(f"  Data Quality: OK (last gap {gap:.0f}s)")

    if kernel_counter is not None:
        lines.append("")
        lines.append(f"  {style.BOLD}KERNEL COUNTER -- since last interface counter reset{style.RESET}")
        if kernel_counter.get("ok"):
            lines.append(f"    RX: {_format_bytes_human(kernel_counter['rx_bytes'])}  "
                          f"TX: {_format_bytes_human(kernel_counter['tx_bytes'])}  "
                          f"Combined: {_format_bytes_human(kernel_counter['combined_bytes'])}")
        else:
            lines.append(f"    {style.GRAY}unavailable{style.RESET}")
        lines.append(f"    Source: {kernel_counter.get('source', 'unavailable')}")
        lines.append(f"    {style.GRAY}{kernel_counter.get('reset_semantics', '')}{style.RESET}")

    lines.append(f"\n  {style.GRAY}Download (RX) = bytes received by this HOST's monitored interface. "
                 f"Upload (TX) = bytes transmitted. Total Traffic = Download + Upload. These are "
                 f"from the physical host's perspective, not necessarily any one VPS customer's "
                 f"perspective. GB/TB here are decimal (10^9/10^12 bytes).{style.RESET}")
    return "\n".join(lines)


def render_live_hostnet_panel(interface: str, live_speed: dict, live_counters_ok: bool,
                               cumulative: dict, recent_sample: dict, style: Style,
                               display_tz: str = "UTC") -> str:
    """The TRUE live screen (v1.7.2, Part 1 of the live-traffic fix): `live_speed` is derived
    from TWO SEQUENTIAL RAW READS of /sys/class/net/<interface>/statistics/{rx,tx}_bytes taken
    roughly a second apart by the caller's refresh loop -- NEVER from the persistent 5-minute
    hostnet sampler, and NEVER written back into hostnet's database (this function and its
    caller are read-only with respect to that persistent accounting; see action_view_hostnet).

    `live_counters_ok` is False when the monitored interface's kernel counters could not be
    read this tick (e.g. the interface was removed) -- in that case an explicit stale/
    unavailable warning is shown and no live speed is fabricated, even if a previous tick had
    a valid reading."""
    lines = [f"{style.BOLD}{style.ACCENT}LIVE HOST TRAFFIC -- {interface}{style.RESET}"]
    if not live_counters_ok:
        lines.append(f"  {style.RED}WARNING: live kernel counters for '{interface}' are "
                      f"currently unavailable -- showing no live speed rather than a stale "
                      f"or fabricated value.{style.RESET}")
    elif live_speed is None:
        lines.append(f"  {style.GRAY}Live Download (RX): measuring... (first sample this view){style.RESET}")
        lines.append(f"  {style.GRAY}Live Upload (TX):   measuring...{style.RESET}")
        lines.append(f"  {style.GRAY}Live Combined:      measuring...{style.RESET}")
    else:
        rx_bps, tx_bps = live_speed["rx_bytes_per_sec"], live_speed["tx_bytes_per_sec"]
        combined_bps = rx_bps + tx_bps
        for label, value in (("Live Download (RX)", rx_bps), ("Live Upload (TX)", tx_bps),
                              ("Live Combined", combined_bps)):
            bit_str, byte_str = _format_dual_speed_human(value)
            lines.append(f"  {label}:")
            lines.append(f"      {style.BOLD}{style.GREEN}{bit_str}{style.RESET}")
            lines.append(f"      {style.GREEN}{byte_str}{style.RESET}")
    lines.append(f"  {style.GRAY}(live speed refreshes ~1x/sec from this host's live kernel "
                 f"counters -- separate from, and never affecting, the 5-minute persistent "
                 f"sampler below){style.RESET}")
    lines.append("")

    if cumulative is None:
        lines.append(f"  {style.GRAY}No persistent samples recorded yet for this interface.{style.RESET}")
    else:
        rx_total = cumulative["cumulative_rx_bytes"]
        tx_total = cumulative["cumulative_tx_bytes"]
        lines.append(f"  Persistent Download (RX) Total: {_format_bytes_human(rx_total)}")
        lines.append(f"  Persistent Upload (TX) Total:   {_format_bytes_human(tx_total)}")
        lines.append(f"  Persistent Total Traffic:       {_format_bytes_human(rx_total + tx_total)}")
        if recent_sample:
            lines.append(f"  Latest Persistent Sample:       "
                          f"{format_local_time(recent_sample['sampled_at'], display_tz)}")
        if recent_sample and recent_sample.get("discontinuity_type"):
            lines.append(f"  {style.YELLOW}Monitoring Health: discontinuity "
                          f"({recent_sample['discontinuity_type']}) at last persistent sample{style.RESET}")
        else:
            lines.append(f"  Monitoring Health: OK")

    lines.append(f"\n  {style.GRAY}Download (RX) = bytes received by this HOST's monitored "
                 f"interface. Upload (TX) = bytes transmitted. From the physical host's "
                 f"perspective, not necessarily any one VPS customer's perspective.{style.RESET}")
    return "\n".join(lines)


class _RawTerminalGuard:
    """Context manager for responsive single-key input (Part 2): puts stdin into cbreak mode
    (keys read immediately, no Enter required, no local echo of control keys) and GUARANTEES
    the original terminal attributes are restored in a `finally`-equivalent `__exit__` on
    EVERY exit path -- normal return, `break`, or any exception including KeyboardInterrupt.
    Never used if `sys.stdin` isn't a real tty (see supports_raw_input())."""

    def __init__(self):
        self._fd = None
        self._old_settings = None

    def __enter__(self):
        import termios
        import tty
        self._fd = sys.stdin.fileno()
        self._old_settings = termios.tcgetattr(self._fd)
        tty.setcbreak(self._fd)
        return self

    def __exit__(self, exc_type, exc, tb):
        if self._old_settings is not None:
            import termios
            termios.tcsetattr(self._fd, termios.TCSADRAIN, self._old_settings)
        return False  # never swallow exceptions -- callers handle KeyboardInterrupt themselves


def supports_raw_input() -> bool:
    """False in any environment where cbreak-mode single-key input can't work (piped stdin,
    not a tty, termios unavailable) -- the live screen must fall back gracefully rather than
    raise, per the explicit 'graceful fallback' requirement."""
    try:
        import termios  # noqa: F401
    except ImportError:
        return False
    try:
        return sys.stdin.isatty()
    except Exception:
        return False


def poll_single_key(timeout_seconds: float):
    """Non-blocking (bounded-wait) single-character read -- returns None if no key arrived
    within `timeout_seconds`, otherwise the one character read. Uses select() so the live
    refresh loop never blocks waiting for input the way a bare input() call would (that bare
    call is the confirmed root cause of the old hostnet screen never updating without
    Enter -- see action_view_hostnet)."""
    import select
    ready, _, _ = select.select([sys.stdin], [], [], timeout_seconds)
    if not ready:
        return None
    return sys.stdin.read(1)


def compute_live_speed(prev_counters, rx, tx, now_mono):
    """Pure delta/sec calculation from two sequential raw counter reads: `prev_counters` is
    either None (no prior reading this view -- e.g. the very first tick) or (prev_rx, prev_tx,
    prev_mono). Returns None (never a fabricated rate) if there's no prior reading, no elapsed
    time, or either counter went backwards (a counter reset/interface replacement -- see
    hostnet.py's own discontinuity handling for the persistent-sample equivalent of this same
    rule: a decrease is never reported as negative throughput, and never silently absorbed into
    a positive one either)."""
    if prev_counters is None:
        return None
    prev_rx, prev_tx, prev_mono = prev_counters
    dt = now_mono - prev_mono
    if dt <= 0 or rx < prev_rx or tx < prev_tx:
        return None
    return {"rx_bytes_per_sec": (rx - prev_rx) / dt, "tx_bytes_per_sec": (tx - prev_tx) / dt}


def read_live_interface_counters(interface: str):
    """ONE raw read of /sys/class/net/<interface>/statistics/{rx,tx}_bytes -- the same
    primitive hostinfo.py already uses elsewhere, reused here (not reimplemented) so there is
    exactly one code path that touches these sysfs files. Returns (rx_bytes, tx_bytes) as ints,
    or (None, None) if either counter couldn't be read (interface removed, permissions, etc).
    Never writes anywhere; never touches hostnet's persistent database."""
    iface_dir = Path("/sys/class/net") / interface
    rx = hostinfo._read_interface_counter(iface_dir, "rx_bytes")
    tx = hostinfo._read_interface_counter(iface_dir, "tx_bytes")
    if isinstance(rx, int) and isinstance(tx, int):
        return rx, tx
    return None, None


# ---------- menu actions ---------------------------------------------------------------------

def _confirm(prompt: str) -> bool:
    try:
        return input(f"{prompt} [y/N]: ").strip().lower() == "y"
    except EOFError:
        return False


def action_install(style: Style):
    """Unified installer entry point (v1.8.0 Part 17): detects fresh vs. existing install
    and offers the right path -- fresh install, upgrade, repair, or rollback after a failed
    one. Reconfiguring an already-installed optional module stays on its own dedicated
    "Configure ..." screen (Telegram/Web/Relay Worker/Remote Agent/Backup Schedule/
    Timezone) rather than being duplicated here."""
    import installer as inst
    state = inst.detect_installation_state(renewal_cli.CONFIG_DIR, renewal_cli.STATE_DIR)

    if not state["existing"]:
        print("No existing installation detected -- running a fresh install.")
        renewal_cli.cmd_install(argparse.Namespace())
        return

    print(f"Existing installation detected (nodes.json={state['has_nodes']}, "
          f"policy.json={state['has_policy']}, databases={state['db_files']}).")
    print("All existing Virtualizor renewal configuration and historical SQLite records "
          "are preserved by every path below.")
    choice = input("[u]pgrade / [r]epair / [b]ack to menu: ").strip().lower()

    if choice == "u":
        result = inst.upgrade(renewal_cli.CONFIG_DIR, renewal_cli.STATE_DIR, renewal_cli.BACKUP_DIR)
        print(f"Upgrade {'succeeded' if result['ok'] else 'FAILED'}. "
              f"Pre-upgrade backup: {result['backup']}")
    elif choice == "r":
        result = inst.repair(renewal_cli.CONFIG_DIR, renewal_cli.STATE_DIR, renewal_cli.BACKUP_DIR)
        print(f"Repair {'succeeded' if result['ok'] else 'FAILED'}. "
              f"Pre-repair backup: {result['backup']}")
        if result["fixed_permissions"]:
            print(f"Fixed loosened permissions on: {result['fixed_permissions']}")
    else:
        print("Cancelled.")
        return

    health = inst.health_check(renewal_cli.CONFIG_DIR, renewal_cli.STATE_DIR)
    if health["ok"]:
        print(f"{style.GREEN}Post-change health check: OK.{style.RESET}")
    else:
        print(f"{style.RED}Post-change health check found problems:{style.RESET}")
        for problem in health["problems"]:
            print(f"  - {problem}")
        print("If this change should be undone, use:")
        print("  tixo-renewal install-rollback --backup-file <the pre-change backup "
              "printed above> --yes")


def action_dashboard(style: Style):
    data = collect_dashboard_data(renewal_cli.CONFIG_DIR, renewal_cli.STATE_DIR)
    tz = load_display_tz(renewal_cli.CONFIG_DIR)
    print(render_dashboard(data, style, display_tz=tz))


def action_configure_timezone():
    import host_time as ht
    current = load_display_tz(renewal_cli.CONFIG_DIR)
    suggested_host_tz = ht.detect_default_display_timezone()
    if suggested_host_tz != current:
        print(f"Detected host system timezone: {suggested_host_tz} (current display "
              f"setting: {current})")
    raw = input(f"Display timezone (IANA name, e.g. Asia/Tehran) [{current}]: ").strip() or current
    try:
        save_display_tz(renewal_cli.CONFIG_DIR, raw)
    except ValueError as e:
        print(f"Rejected: {e}")
        return
    print(f"Display timezone set to {raw}. This only affects how times are SHOWN in this "
          f"menu -- the host's actual system timezone is never changed.")

    current_pref = ht.load_calendar_preference(renewal_cli.CONFIG_DIR)
    pref_raw = input(f"Calendar preference [{current_pref}] "
                      f"({'/'.join(ht.VALID_CALENDAR_PREFERENCES)}): ").strip() or current_pref
    try:
        ht.save_calendar_preference(renewal_cli.CONFIG_DIR, pref_raw)
    except ValueError as e:
        print(f"Rejected: {e}")
        return
    print(f"Calendar preference set to {pref_raw}.")


def action_configure_gift():
    raw = input("Monthly renewal gift in GB (0 is valid): ")
    try:
        gift = parse_gift_gb(raw)
    except ValueError as e:
        print(f"Rejected: {e}")
        return
    path = os.path.join(renewal_cli.CONFIG_DIR, "policy.json")
    cfg = pol.load_policy_config(path)
    import json
    data = json.loads(Path(path).read_text())
    data["global_defaults"]["monthly_grant_gb"] = str(gift)
    tmp = path + ".tmp"
    Path(tmp).write_text(json.dumps(data, indent=2) + "\n")
    os.replace(tmp, path)
    print(f"Monthly gift set to {gift} GB.")


def action_configure_intervals():
    try:
        monitor_min = renewal_cli.validate_interval_minutes(
            input(f"Monitor interval in minutes [{renewal_cli.DEFAULT_MONITOR_INTERVAL_MIN}]: ")
            or renewal_cli.DEFAULT_MONITOR_INTERVAL_MIN)
        apply_min = renewal_cli.validate_interval_minutes(
            input(f"Apply interval in minutes [{renewal_cli.DEFAULT_APPLY_INTERVAL_MIN}]: ")
            or renewal_cli.DEFAULT_APPLY_INTERVAL_MIN)
        notifier_min = renewal_cli.validate_interval_minutes(
            input(f"Notifier interval in minutes [{renewal_cli.DEFAULT_NOTIFIER_INTERVAL_MIN}]: ")
            or renewal_cli.DEFAULT_NOTIFIER_INTERVAL_MIN)
    except ValueError as e:
        print(f"Rejected: {e}")
        return
    renewal_cli.write_systemd_units(monitor_min, apply_min, notifier_min)
    print(f"Regenerated systemd templates in {renewal_cli.SYSTEMD_OUT_DIR} "
          f"(monitor={monitor_min}min, apply={apply_min}min, notifier={notifier_min}min).")
    if os.geteuid() == 0 and _confirm("Install these into /etc/systemd/system and restart the timers now?"):
        units = ["virt-renewal-monitor.service", "virt-renewal-monitor.timer",
                  "virt-renewal-apply.service", "virt-renewal-apply.timer",
                  "virt-renewal-readiness-notifier.service", "virt-renewal-readiness-notifier.timer"]
        src_paths = [os.path.join(renewal_cli.SYSTEMD_OUT_DIR, u) for u in units
                     if os.path.exists(os.path.join(renewal_cli.SYSTEMD_OUT_DIR, u))]
        subprocess.run(["cp"] + src_paths + ["/etc/systemd/system/"], check=False)
        subprocess.run(["systemctl", "daemon-reload"], check=False)
        subprocess.run(["systemctl", "restart", "virt-renewal-monitor.timer",
                         "virt-renewal-apply.timer", "virt-renewal-readiness-notifier.timer"],
                        check=False)
        print("Applied. Restarting a timer re-reads its schedule; no catch-up run occurs "
              "(Persistent=true is never set).")
    else:
        print("Not applied to /etc/systemd/system -- re-run as root and confirm to apply, "
              "or copy the files yourself.")


def action_toggle_auto_renewal(enable: bool, style: "Style" = None):
    """v1.10.3: this used to only ever flip policy.json's auto_renewal_enabled boolean,
    leaving production-write authorization (WRITE_APPROVED) and the write-capable apply
    timer as two SEPARATE, undocumented manual steps -- exactly the confusing,
    multi-step experience this was rewritten to eliminate (see
    installer.enable_auto_renewal/disable_auto_renewal's docstrings for the full
    rationale). All interactive confirmation lives HERE; the actual state changes are a
    single shared implementation with the CLI's `enable-auto-renewal`/`disable-auto-renewal`
    commands, so the two surfaces can never drift apart."""
    import installer as inst
    style = style or Style(enabled=False)

    if enable:
        print(f"{style.BOLD}Enabling automatic renewal will:{style.RESET}")
        print("  1. Create renewal-config/WRITE_APPROVED -- production write capability.")
        print("  2. Set policy.json global_defaults.auto_renewal_enabled = true.")
        print("  3. Install and enable the write-capable virt-renewal-apply timer "
              "(requires root).")
        print("\nAfter this, VPS instances whose policy marks them eligible will have "
              "their bandwidth renewal actually WRITTEN to Virtualizor by the timer, "
              "unattended.")

        legacy = inst.detect_legacy_bandwidth_automation()
        override_legacy = False
        if legacy["active_write_capable"]:
            print(f"\n{style.RED}WARNING: a foreign, write-capable bandwidth automation "
                  f"cron job is already active on this host: "
                  f"{legacy['found_active']}{style.RESET}")
            print("Running two independent, mutually-unaware automatic writers is exactly "
                  "how a renewal can be double-applied. This screen will NOT disable or "
                  "modify that job -- only you can confirm it is safe to proceed anyway.")
            if not _confirm("Proceed anyway, acknowledging this exact risk?"):
                print("Cancelled -- no changes made.")
                return
            override_legacy = True

        if not _confirm("Grant production-write authorization and enable automatic renewal now?"):
            print("Cancelled -- no changes made.")
            return
        result = inst.enable_auto_renewal(renewal_cli.CONFIG_DIR, renewal_cli.SYSTEMD_OUT_DIR,
                                           override_legacy_write_conflict=override_legacy)
    else:
        print("Disabling automatic renewal will remove WRITE_APPROVED (production write "
              "capability), set auto_renewal_enabled=false, and stop/disable the apply "
              "timer -- always all together. Monitoring, inventory, and all historical "
              "data are NOT touched.")
        if not _confirm("Disable automatic renewal and revoke write authorization now?"):
            print("Cancelled -- no changes made.")
            return
        result = inst.disable_auto_renewal(renewal_cli.CONFIG_DIR, renewal_cli.SYSTEMD_OUT_DIR)

    for step in result["steps"]:
        print(f"  {style.GREEN}-{style.RESET} {step}")
    for problem in result["problems"]:
        print(f"  {style.RED}!{style.RESET} {problem}")

    final_color = style.GREEN if result["ok"] else style.RED
    action_word = "ENABLED" if enable else "DISABLED"
    print(f"\n{final_color}Automatic renewal {action_word}"
          f"{'' if result['ok'] else ' WITH PROBLEMS -- see above'}.{style.RESET}")


def action_view_logs():
    print(_systemctl("status", "virt-renewal-apply.service", "--no-pager", "-n", "20"))
    for node in nodes_mod.load_nodes(os.path.join(renewal_cli.CONFIG_DIR, "nodes.json")):
        db_path = node.db_path(renewal_cli.STATE_DIR)
        if not os.path.exists(db_path):
            continue
        conn = sm.open_db(db_path)
        rows = conn.execute(
            "SELECT operation_id, vpsid, status, requested_new_quota_gb, verified_after_quota_gb "
            "FROM operations ORDER BY created_at DESC LIMIT 10").fetchall()
        conn.close()
        print(f"\nRecent operations for node '{node.node_id}':")
        for r in rows:
            print(f"  {r}")


def action_check_updates(style: "Style" = None):
    """v1.10.2: this used to only ever PRINT the comparison -- it now offers a real,
    explicitly-confirmed apply. The actual download/verify/backup/apply/rollback logic
    lives entirely in updater.py + renewal_cli.cmd_update_apply (never re-implemented
    here) -- this function is purely the interactive confirmation + re-exec-after-success
    orchestration, consistent with every other destructive menu action in this file."""
    style = style or Style(enabled=False)
    result = check_for_update()
    if not result["ok"]:
        print(f"Could not check for updates: {result['error']}")
        return
    print(f"Installed version: {result['current']}")
    print(f"Latest release:    v{result['latest']}")
    if not result["update_available"]:
        print("Already up to date.")
        return

    print(f"\n{style.BOLD}{style.ACCENT}Update available: v{result['current']} -> "
          f"v{result['latest']}{style.RESET}")
    print(f"  {result['url']}")
    if not _confirm("Download, verify, and apply this update now? A full backup is taken "
                    "first and any failure is automatically rolled back"):
        print("Not applying. You can also run this noninteractively any time: "
              "renewal_cli.py update-apply --yes")
        return

    rc = renewal_cli.cmd_update_apply(argparse.Namespace(version=None, yes=True, force=False))
    if rc != 0:
        print(f"\n{style.RED}Update failed -- see details above. The previous install "
              f"remains in place and fully functional.{style.RESET}")
        return

    print(f"\n{style.GREEN}Update applied successfully.{style.RESET} Reopening the "
          f"updated menu...")
    # Re-exec a FRESH process from the (now-updated) menu.py on disk -- this process
    # already has the OLD code loaded in memory, so simply "continuing the loop" would
    # silently keep running stale code even though the files on disk have changed. This
    # is the only way to genuinely "reopen the updated menu", not a lookalike of it.
    os.execv(sys.executable, [sys.executable, os.path.abspath(__file__)])


def action_backup():
    renewal_cli.cmd_backup(argparse.Namespace())


def action_restore():
    for node in nodes_mod.load_nodes(os.path.join(renewal_cli.CONFIG_DIR, "nodes.json")):
        backups = __import__("backup").list_backups(renewal_cli.BACKUP_DIR)
        print(f"Available backups: {backups}")
    name = input("Backup filename to restore (exact, or blank to cancel): ").strip()
    if not name:
        print("Cancelled.")
        return
    node_id = input("Node id to restore into: ").strip()
    if not _confirm(f"Restore {name} into node '{node_id}'? This overwrites the live ledger"):
        print("Cancelled.")
        return
    renewal_cli.cmd_rollback(argparse.Namespace(node=node_id, backup_file=name, yes=True))


def action_uninstall(style: "Style" = None):
    """v1.10.2: this used to only ever remove LOCALLY GENERATED systemd unit template
    copies and print manual commands for the operator to run themselves -- leaving all
    application code, any actually-installed systemd units, and the global wrapper behind.
    The real two-mode logic lives entirely in uninstaller.py + renewal_cli.cmd_uninstall
    (never re-implemented here) -- this function is purely the interactive mode-selection,
    confirmation, and (critically) clean-process-exit orchestration.

    Because a successful uninstall/purge DELETES this very file (lib/menu.py) and its
    siblings, this function must NEVER return to the normal menu loop afterward -- doing so
    would either crash on the next redraw (code gone) or, worse, silently keep running the
    OLD in-memory module as if nothing happened. It calls sys.exit() directly instead."""
    style = style or Style(enabled=False)

    print(f"{style.BOLD}{style.ACCENT}Uninstall TixoCloud Control Center{style.RESET}")
    print("  1. Standard -- removes application code and systemd services/timers;")
    print("     PRESERVES configuration, secrets, databases, ledgers, and backups.")
    print("  2. Full purge -- also permanently removes configuration, secrets, databases,")
    print("     and renewal ledgers. Backups are still never removed by this (separate step).")
    choice = input("Choose [1/2, anything else cancels]: ").strip()
    if choice not in ("1", "2"):
        print("Cancelled.")
        return
    purge = choice == "2"

    preview = un.preview_uninstall(renewal_cli.WORKSPACE_ROOT, purge=purge)
    print(f"\n{style.BOLD}Preview (nothing has been changed yet):{style.RESET}")
    print(f"  Will stop/disable/remove systemd units: {preview['will_stop_disable_units'] or '(none installed)'}")
    print(f"  Will remove: {preview['will_remove_entries']}")
    print(f"  Will preserve: {preview['will_preserve_entries']}")
    if preview["unknown_entries_never_touched"]:
        print(f"  {style.YELLOW}Found entries NOT created by this installer -- never "
              f"touched: {preview['unknown_entries_never_touched']}{style.RESET}")

    if purge:
        print(f"\n{style.RED}{style.BOLD}This permanently deletes configuration, secrets, "
              f"databases, and renewal ledgers. This cannot be undone.{style.RESET}")
        typed = input(f"Type EXACTLY '{renewal_cli.REQUIRED_PURGE_PHRASE}' to proceed, "
                       f"anything else cancels: ")
        if typed != renewal_cli.REQUIRED_PURGE_PHRASE:
            print("Cancelled.")
            return
    else:
        typed = input("Type EXACTLY 'UNINSTALL' to proceed, anything else cancels: ")
        if typed != "UNINSTALL":
            print("Cancelled.")
            return

    delete_backups = False
    if preview["will_preserve_entries"] and "backups" in preview["will_preserve_entries"]:
        delete_backups = _confirm("Also permanently delete backup archives? (separate, "
                                   "extra-explicit confirmation follows if yes)")

    args = argparse.Namespace(purge=purge, yes=True,
                               confirm=renewal_cli.REQUIRED_PURGE_PHRASE if purge else None,
                               delete_backups=delete_backups)
    rc = renewal_cli.cmd_uninstall(args)

    print()
    if rc == 0:
        print(f"{style.GREEN}Uninstall complete.{style.RESET} Exiting -- this application's "
              f"own code has been removed, so the menu cannot continue.")
    else:
        print(f"{style.RED}Uninstall finished with problems -- see the report above. "
              f"Exiting.{style.RESET}")
    sys.exit(0 if rc == 0 else 1)


def collect_virtualizor_info() -> dict:
    v_info = {
        "installed": vinfo.detect_virtualizor_installed(),
        "version": vinfo.detect_virtualizor_version(),
        "virtualization_technologies": vinfo.detect_virtualization_technologies(),
        "api": None,
    }
    try:
        import credentials as creds_mod
        path = creds_mod.default_credentials_path(renewal_cli.CONFIG_DIR, "self")
        if os.path.exists(path):
            creds = creds_mod.load_credentials(path)
            v_info["api"] = vinfo.probe_api_latency(creds)
    except Exception:
        pass
    return v_info


def action_system_info(style: Style, show_virtual_interfaces: bool = False,
                        category_filter: str = None, search_term: str = None):
    """v1.7.0: the obsolete 'v' sub-prompt is gone -- host info and Virtualizor info are
    ALWAYS both printed on this one screen, unconditionally, with no extra keystroke able to
    gate either section. The full (unfiltered) network-interface listing is now a completely
    separate, explicitly-labeled main-menu action (see action_system_info_advanced below),
    not a nested prompt inside this screen -- so the default and advanced views are reached
    through two visibly different menu entries, never confusable with each other."""
    throttle_state_path = os.path.join(renewal_cli.STATE_DIR, "thermal-throttle-state.json")
    info = hostinfo.collect_host_info(throttle_state_path=throttle_state_path)
    try:
        import control_center_api as api
        info["host_time_snapshot"] = api.get_host_time_overview(renewal_cli.CONFIG_DIR,
                                                                  renewal_cli.STATE_DIR)
    except Exception:
        pass  # a host-time snapshot failure must never take down the whole system-info screen
    print(render_host_info(info, style, show_virtual_interfaces=show_virtual_interfaces,
                            category_filter=category_filter, search_term=search_term))
    print()
    print(render_virtualizor_info(collect_virtualizor_info(), style))


def _render_interface_section(interfaces: list[dict], style: Style, tag_mode: str,
                               heading: str) -> str:
    """Renders one labeled list of interfaces for the option-4 explorer -- `tag_mode` is
    'category' (show each interface's physical/bridge/virtual classification) or '' (no
    per-row tag, used for the Main view where every row shown is already known-important)."""
    lines = [f"{style.BOLD}{style.ACCENT}{heading}{style.RESET}"]
    if not interfaces:
        lines.append(f"  {style.GRAY}(no interfaces to show){style.RESET}")
    for iface in interfaces:
        tag = hostinfo.classify_interface_category(iface["name"]) if tag_mode == "category" else ""
        lines.append(_format_interface_line(iface, style, tag=tag))
    return "\n".join(lines)


def action_system_info_advanced(style: Style):
    """Network Interfaces explorer (v1.9.0) -- a looping submenu with explicit, visibly
    distinct choices: Main (default) / All / Physical only / Bridges only / Virtual only /
    Search / Back. Pressing Enter at the prompt is exactly equivalent to choosing Main.

    Main NEVER dumps the full interface list -- on a Virtualizor host with dozens of per-VM
    virtual interfaces, Main shows only the genuinely important ones (see
    default_shown_interfaces(): real physical NICs + real bridges, e.g. ens1f1 + viifbr0 in
    production), using actual interface classification/configuration rather than a hardcoded
    name. All/Physical/Bridges/Virtual/Search are explicit, one extra keystroke away -- never
    shown by default. This NEVER changes which interface the hostnet sampler actually reads
    (see hostnet_sync.py) -- display filtering only, and never alters the interfaces
    themselves."""
    all_ifaces = hostinfo.collect_host_info()["network_interfaces"]
    while True:
        clear_screen()
        print(f"{style.BOLD}{style.ACCENT}=== Network Interfaces ==={style.RESET}\n")
        print(f"  {style.ACCENT}1{style.RESET}. Main interfaces (default){style.GRAY} -- "
              f"physical + bridges, never per-VM virtual{style.RESET}")
        print(f"  {style.ACCENT}2{style.RESET}. All interfaces")
        print(f"  {style.ACCENT}3{style.RESET}. Physical only")
        print(f"  {style.ACCENT}4{style.RESET}. Bridges only")
        print(f"  {style.ACCENT}5{style.RESET}. Virtual only")
        print(f"  {style.ACCENT}6{style.RESET}. Search by name")
        print(f"  {style.ACCENT}7{style.RESET}. Back")
        choice = input(f"\n{style.GRAY}Choose [Enter = Main]: {style.RESET}").strip().lower()

        if choice in ("", "1", "main"):
            shown = default_shown_interfaces(all_ifaces)
            section = _render_interface_section(shown, style, tag_mode="",
                                                 heading=f"MAIN ({len(shown)} of {len(all_ifaces)} total)")
        elif choice in ("2", "all"):
            section = _render_interface_section(all_ifaces, style, tag_mode="category",
                                                 heading=f"ALL ({len(all_ifaces)} total)")
        elif choice in ("3", "physical"):
            shown = hostinfo.filter_interfaces(all_ifaces, category="physical")
            section = _render_interface_section(shown, style, tag_mode="",
                                                 heading=f"PHYSICAL ({len(shown)} of {len(all_ifaces)})")
        elif choice in ("4", "bridges", "bridge"):
            shown = hostinfo.filter_interfaces(all_ifaces, category="bridge")
            section = _render_interface_section(shown, style, tag_mode="",
                                                 heading=f"BRIDGES ({len(shown)} of {len(all_ifaces)})")
        elif choice in ("5", "virtual"):
            shown = hostinfo.filter_interfaces(all_ifaces, category="virtual")
            section = _render_interface_section(shown, style, tag_mode="",
                                                 heading=f"VIRTUAL ({len(shown)} of {len(all_ifaces)})")
        elif choice in ("6", "search"):
            search_term = input("Search interface names: ").strip() or None
            shown = hostinfo.filter_interfaces(all_ifaces, search=search_term)
            section = _render_interface_section(
                shown, style, tag_mode="category",
                heading=f"SEARCH '{search_term}' ({len(shown)} of {len(all_ifaces)})")
        elif choice in ("7", "b", "back", "q"):
            return
        else:
            input(f"{style.RED}Invalid choice. Press Enter to continue.{style.RESET}")
            continue

        print()
        print(section)
        input(f"\n{style.GRAY}Press Enter to return to this menu.{style.RESET}")


def _inventory_db_path() -> str:
    return os.path.join(renewal_cli.STATE_DIR, "inventory.sqlite3")


def action_inventory_sync(node_id: str = "self", style: Style = None):
    style = style or Style(enabled=False)
    import credentials as creds_mod
    path = creds_mod.default_credentials_path(renewal_cli.CONFIG_DIR, node_id)
    if not os.path.exists(path):
        print(f"No stored credentials for node '{node_id}' -- configure them first.")
        return
    creds = creds_mod.load_credentials(path)
    conn = inv.open_db(_inventory_db_path())
    result = isync.run_inventory_sync(conn, node_id, creds, renewal_cli.STATE_DIR)
    if result["status"] == "OK":
        d = result["diff"]
        fetched, total = result.get("fetched_count"), result.get("authoritative_total")
        if total is not None and fetched != total:
            print(f"{style.BOLD}{style.RED}*** INCOMPLETE INVENTORY ***{style.RESET}")
            print(f"  Fetched {fetched} of {total} VPSs reported by server metadata.")
        else:
            coverage = f" (coverage {fetched}/{total})" if total is not None else ""
            print(f"{style.GREEN}Inventory sync OK{style.RESET}{coverage}: "
                  f"+{d['added_count']} added, -{d['removed_count']} removed, "
                  f"{d['modified_count']} modified (configuration changes only).")
        if d["quota_changed"]:
            print(f"  Quota changes detected on vpsid: {d['quota_changed']}")
        if d.get("usage_trend"):
            print(f"  {style.GRAY}{len(d['usage_trend'])} VPS had routine bandwidth usage "
                  f"change only (not shown as modified){style.RESET}")
    elif result["status"] == "ALREADY_RUNNING":
        print("An inventory sync is already running -- try again shortly.")
    elif result["status"] == "PARTIAL":
        print(f"{style.BOLD}{style.RED}*** INCOMPLETE INVENTORY ***{style.RESET}")
        print(f"  {result['error']}")
        fetched, total = result.get("fetched_count"), result.get("authoritative_total")
        if fetched is not None:
            print(f"  Fetched {fetched} of {total if total is not None else '?'} VPSs.")
        print("  Not treated as a change -- the previous snapshot remains current, and no "
              "VPS was reported as deleted because of this incomplete sync.")
    else:
        print(f"{style.RED}Inventory sync ERROR: {result['error']}{style.RESET}")


def _render_coverage_banner(sync_info: dict, style: Style) -> str:
    if sync_info is None:
        return f"{style.GRAY}No inventory sync has run yet.{style.RESET}"
    total = sync_info.get("authoritative_total")
    count = sync_info["record_count"]
    if total is not None and count != total:
        return (f"{style.BOLD}{style.RED}*** INCOMPLETE INVENTORY: {count} of {total} "
                f"VPSs ***{style.RESET}")
    coverage = f" (coverage {count}/{total})" if total is not None else " (coverage unknown)"
    return f"{style.GREEN}Snapshot complete{style.RESET}{coverage}"


def _merge_verified_created_epochs(records: list, node_id: str) -> None:
    """v1.10.13: merges each VPS's verified creation epoch (shadow_monitor's identities
    table) into its inventory record IN PLACE, so render_vps_table can show it in
    extra-wide terminals -- the SAME source of truth render_vps_detail's enrichment
    already uses (_vps_renewal_detail_info), never a second, divergent source. Best
    effort -- a missing/unreadable monitor database just leaves verified_created_epoch
    unset (rendered honestly as 'unknown'), never crashes the inventory screen."""
    try:
        monitor_db_path = os.path.join(renewal_cli.STATE_DIR, f"{node_id}.sqlite3")
        if not os.path.exists(monitor_db_path):
            return
        monitor_conn = sm.open_db(monitor_db_path)
        try:
            created_by_vpsid = dict(monitor_conn.execute("SELECT vpsid, created_epoch FROM identities"))
        finally:
            monitor_conn.close()
        for r in records:
            r["verified_created_epoch"] = created_by_vpsid.get(r["vpsid"])
    except Exception:
        pass


def action_inventory_view(style: Style, node_id: str = "self"):
    conn = inv.open_db(_inventory_db_path())
    records = inv.latest_records(conn, node_id)
    _merge_verified_created_epochs(records, node_id)
    display_tz = load_display_tz(renewal_cli.CONFIG_DIR)
    settings = load_dashboard_settings(renewal_cli.CONFIG_DIR)
    threshold = Decimal(settings["usage_threshold_percent"])
    sync_info = inv.last_sync_info(conn, node_id)
    state = isync.load_sync_state(renewal_cli.STATE_DIR)
    freshness = isync.classify_freshness(
        sync_info["captured_at"] if sync_info else None, state["last_attempt_status"],
        settings["refresh_interval_minutes"])

    page = 1
    page_size = 20
    search = None
    status_filter = None
    sort_by = "vpsid"
    while True:
        # v1.7.0 fix: clear and redraw the ENTIRE screen on every loop iteration -- the
        # previous version never cleared between page/search/filter actions, so each new
        # (often shorter, filtered) table render scrolled in underneath the previous one's
        # leftover rows, producing exactly the "confusing output and repeated partial table
        # rows" the operator reported. Every iteration now starts from a clean screen.
        clear_screen()
        print(f"{style.GRAY}TixoCloud Control Center{style.RESET} {style.ACCENT}>{style.RESET} "
              f"{style.BOLD}View VPS inventory & analytics{style.RESET}")
        print(f"{style.GRAY}{'-' * 60}{style.RESET}\n")
        print(_render_coverage_banner(sync_info, style))
        print(f"Freshness: {freshness}" + (f"   Last sync: {format_local_time(sync_info['captured_at'], load_display_tz(renewal_cli.CONFIG_DIR))}" if sync_info else ""))
        print()

        filtered = filter_and_sort_vps(records, search=search, status_filter=status_filter, sort_by=sort_by)
        page_records, page, total_pages = paginate(filtered, page=page, page_size=page_size)
        print(render_vps_table(page_records, style, display_tz=display_tz))
        print(f"\n  Page {page}/{total_pages}  ({len(filtered)} matching of {len(records)} total)  "
              f"sorted by: {sort_by}")
        print(f"  {style.GRAY}[n]ext page  [p]rev page  [s]earch  [f]ilter status  [o]rder/sort  "
              f"[d] VPS detail  [c]lear filters  [r]efresh now (manual override)  [0] back{style.RESET}")
        choice = input("> ").strip().lower()
        if choice in ("0", ""):
            break
        elif choice == "o":
            raw = input("Sort by (id/name/quota/usage), blank keeps current: ").strip().lower()
            sort_map = {"id": "vpsid", "name": "hostname", "quota": "quota_gb", "usage": "used_gb"}
            if raw in sort_map:
                sort_by = sort_map[raw]
            page = 1
        elif choice == "n":
            page = min(page + 1, total_pages)  # clamped -- never silently drifts past the real last page
        elif choice == "p":
            page = max(page - 1, 1)
        elif choice == "s":
            search = input("Search (VPS ID, hostname): ").strip() or None
            page = 1
        elif choice == "f":
            status_filter = input("Runtime status filter (running/stopped/suspended/unavailable, "
                                   "blank clears): ").strip() or None
            page = 1
        elif choice == "c":
            search, status_filter, page = None, None, 1
        elif choice == "r":
            print(f"{style.GRAY}Inventory normally refreshes automatically on its own "
                  f"schedule -- this forces one extra read-only sync right now.{style.RESET}")
            action_inventory_sync(node_id, style=style)
            records = inv.latest_records(conn, node_id)
            _merge_verified_created_epochs(records, node_id)
            sync_info = inv.last_sync_info(conn, node_id)
            state = isync.load_sync_state(renewal_cli.STATE_DIR)
            freshness = isync.classify_freshness(
                sync_info["captured_at"] if sync_info else None, state["last_attempt_status"],
                settings["refresh_interval_minutes"])
            input(f"{style.GRAY}Press Enter to continue.{style.RESET}")
        elif choice == "d":
            vpsid_raw = input("VPS ID to view: ").strip()
            try:
                vpsid = int(vpsid_raw)
                detail = next((r for r in records if r["vpsid"] == vpsid), None)
            except ValueError:
                detail = None
            if detail is None:
                print(f"{style.RED}No VPS with id {vpsid_raw!r} in the current snapshot.{style.RESET}")
            else:
                print(render_vps_detail(detail, style, node_id=node_id))
        else:
            print("Unrecognized option.")

    print()
    print(render_analytics_summary(
        analytics.compute_bandwidth_analytics(records, usage_threshold_percent=threshold), style))


def action_configure_dashboard_settings():
    settings = load_dashboard_settings(renewal_cli.CONFIG_DIR)
    try:
        refresh = input(f"Dashboard refresh interval in minutes "
                         f"[{settings['refresh_interval_minutes']}]: ").strip() \
                  or settings["refresh_interval_minutes"]
        threshold = input(f"Usage alert threshold percent "
                           f"[{settings['usage_threshold_percent']}]: ").strip() \
                    or settings["usage_threshold_percent"]
        save_dashboard_settings(renewal_cli.CONFIG_DIR, refresh_interval_minutes=refresh,
                                 usage_threshold_percent=threshold)
    except ValueError as e:
        print(f"Rejected: {e}")
        return
    print("Dashboard settings updated.")


def action_configure_hostnet_interface():
    """Topology-aware selection (see net_topology.py): auto-detected bond/bridge members
    are excluded entirely (the aggregate already represents them); when exactly one
    candidate remains with high confidence, it's offered as the default but STILL requires
    explicit operator confirmation before saving -- this function never auto-selects
    without that confirmation step, matching the 'clear operator confirmation' requirement
    even in the single-candidate case."""
    import net_topology
    result = hostnet_sync.suggest_interfaces()
    current = hostnet_sync.load_settings(renewal_cli.CONFIG_DIR).get("interface")
    print(f"Currently monitored interface: {current or '(none configured)'}")
    candidates = result["candidates"]
    if result["excluded"]:
        print(f"\n{len(result['excluded'])} interface(s) excluded (virtual, uninformative, "
              f"or a bond/bridge member that would double-count):")
        for e in result["excluded"]:
            print(f"    {e['name']}: {e['exclusion_reason']}")
    if not candidates:
        print("\nNo suitable candidate interfaces detected.")
        return
    print(f"\nCandidates (most active first):")
    for i, c in enumerate(candidates, 1):
        rx = c.get("rx_bytes"); tx = c.get("tx_bytes")
        marker = " <- recommended" if result["auto_selected"] == c["name"] else ""
        print(f"  {i}. {c['name']}  [{net_topology.recommendation_reason(c)}]  "
              f"rx={rx if rx != 'unavailable' else '?'} tx={tx if tx != 'unavailable' else '?'}{marker}")
    if result["auto_selected"]:
        print(f"\nExactly one non-overlapping candidate was identified with high confidence.")
    else:
        print(f"\nMultiple plausible choices remain (see topology notes above) -- "
              f"an explicit choice is required, nothing will be guessed.")
    default_prompt = f" [{result['auto_selected']}]" if result["auto_selected"] else ""
    raw = input(f"Select a number to monitor, or type an interface name{default_prompt}, "
                f"blank to cancel: ").strip()
    if not raw and result["auto_selected"]:
        chosen = result["auto_selected"]
    elif not raw:
        print("Cancelled.")
        return
    else:
        try:
            idx = int(raw) - 1
            chosen = candidates[idx]["name"]
        except (ValueError, IndexError):
            chosen = raw
    if not _confirm(f"Monitor interface '{chosen}' for host network accounting?"):
        print("Cancelled.")
        return
    try:
        hostnet_sync.save_monitored_interface(renewal_cli.CONFIG_DIR, chosen, confirmed=True,
                                               state_dir=renewal_cli.STATE_DIR)
    except ValueError as e:
        print(f"Rejected: {e}")
        return
    print(f"Now monitoring '{chosen}'. Sampling runs on its own schedule, independent of "
          f"renewal/inventory timers; use 'Host network traffic' to view it, or run a "
          f"sample manually with the hostnet-sync CLI command.")


LIVE_REFRESH_INTERVAL_SECONDS = 1.0


def action_view_hostnet(style: Style):
    """TRUE LIVE SCREEN (v1.7.2, Parts 1+2 of the live-traffic fix). ROOT CAUSE of the old
    behavior: this function used to render the panel ONCE and then call a blocking `input()`
    (see git history) -- nothing re-rendered until Enter was pressed. Fixed here with an
    actual refresh loop that reads live kernel counters directly (read_live_interface_
    counters, never hostnet.record_sample -- the persistent 5-minute sampler is untouched)
    and polls for a single key each tick (poll_single_key) instead of blocking on input().

    Navigation: '0' or 'q' exits immediately; Ctrl+C exits gracefully (caught, no traceback).
    Terminal state is restored on every exit path via _RawTerminalGuard's __exit__, which
    runs even when the loop exits via an exception. If stdin isn't a real tty (piped,
    non-interactive, or termios unavailable), falls back to the old static single-render
    view with an explicit note, rather than hanging or crashing."""
    settings = hostnet_sync.load_settings(renewal_cli.CONFIG_DIR)
    interface = settings.get("interface")
    tz = load_display_tz(renewal_cli.CONFIG_DIR)
    if not interface:
        print(f"{style.YELLOW}No interface configured yet -- use 'Configure host network "
              f"monitoring interface' first.{style.RESET}")
        return
    conn = hostnet.open_db(os.path.join(renewal_cli.STATE_DIR, "hostnet.sqlite3"))

    if not supports_raw_input():
        cumulative = hostnet.get_cumulative(conn, interface)
        live_rate = hostnet.compute_live_throughput(conn, interface)
        recent = hostnet.get_recent_samples(conn, interface, limit=1)
        recent_sample = recent[-1] if recent else None
        import control_center_api as api
        kernel_counter = api.get_live_network_reading(interface)
        kernel_counter["source"] = f"/sys/class/net/{interface}/statistics/{{rx,tx}}_bytes"
        kernel_counter["reset_semantics"] = (
            "Resets to zero on interface reset or host reboot -- NEVER added to the "
            "persistent recorded totals above; reflects only the time since the counter's "
            "last reset.")
        if kernel_counter["ok"]:
            kernel_counter["combined_bytes"] = kernel_counter["rx_bytes"] + kernel_counter["tx_bytes"]
        print(render_hostnet_panel(interface, cumulative, live_rate, recent_sample, style,
                                    display_tz=tz, kernel_counter=kernel_counter))
        print(f"\n  {style.GRAY}(live auto-refresh unavailable in this terminal -- showing a "
              f"single static snapshot instead){style.RESET}")
        input(f"{style.GRAY}[0] Press Enter to return{style.RESET}")
        return

    prev_counters = None  # (rx, tx, monotonic_time) from the previous tick, for delta/sec
    try:
        with _RawTerminalGuard():
            while True:
                rx, tx = read_live_interface_counters(interface)
                now_mono = time.monotonic()
                counters_ok = rx is not None and tx is not None
                live_speed = compute_live_speed(prev_counters, rx, tx, now_mono) if counters_ok else None
                prev_counters = (rx, tx, now_mono) if counters_ok else None  # a gap/unavailable tick must not be bridged into a fake rate

                cumulative = hostnet.get_cumulative(conn, interface)
                recent = hostnet.get_recent_samples(conn, interface, limit=1)
                recent_sample = recent[-1] if recent else None

                clear_screen()
                print(render_live_hostnet_panel(interface, live_speed, counters_ok, cumulative,
                                                 recent_sample, style, display_tz=tz))
                print(f"\n  {style.GRAY}[0] Back   [q] Exit Live View   [Ctrl+C] Back{style.RESET}")

                key = poll_single_key(LIVE_REFRESH_INTERVAL_SECONDS)
                if key in ("0", "q"):
                    break
    except KeyboardInterrupt:
        pass


_TRAFFIC_ANALYTICS_LABELS = (
    ("today", "Today"),
    ("yesterday", "Yesterday"),
    ("last_24_hours", "Last 24 Hours"),
    ("current_week", "Current Week (Mon start)"),
    ("last_7_days", "Last 7 Days"),
    ("current_gregorian_month", "Current Month (Gregorian)"),
    ("previous_gregorian_month", "Previous Month (Gregorian)"),
    ("current_jalali_month", "Current Month (Jalali)"),
    ("previous_jalali_month", "Previous Month (Jalali)"),
    ("all_time", "All-Time Recorded"),
)


def render_traffic_analytics_report(bundle: dict, style: Style, display_tz: str = "UTC") -> str:
    """Renders traffic_analytics.all_periods()'s bundle as a readable report (v1.8.0). Every
    period's coverage_status/coverage_note is always shown alongside its numbers -- a period
    with NO_DATA or PARTIAL_COVERAGE must never be visually indistinguishable from one with
    genuinely-observed zero traffic (see traffic_analytics.py's module docstring)."""
    lines = [f"{style.BOLD}{style.ACCENT}HOST NETWORK -- HISTORICAL TRAFFIC ANALYTICS{style.RESET}"]
    for key, label in _TRAFFIC_ANALYTICS_LABELS:
        r = bundle.get(key)
        if r is None:
            continue
        lines.append(f"\n  {style.BOLD}{label}{style.RESET}")
        if r["coverage_status"] == traffic_analytics.COVERAGE_NO_DATA:
            lines.append(f"    {style.GRAY}No data -- {r['coverage_note']}{style.RESET}")
            continue
        lines.append(f"    Download (RX):   {_format_bytes_human(r['rx_bytes'])}")
        lines.append(f"    Upload (TX):      {_format_bytes_human(r['tx_bytes'])}")
        lines.append(f"    Combined:         {_format_bytes_human(r['combined_bytes'])}")
        if r["avg_combined_bytes_per_sec"] is not None:
            lines.append(f"    Average throughput: {_format_bytes_per_sec_human(r['avg_combined_bytes_per_sec'])}")
        if r.get("peak_combined_bytes_per_sec"):
            lines.append(f"    Peak throughput:     {_format_bytes_per_sec_human(r['peak_combined_bytes_per_sec'])}")
        if r["period_start"]:
            lines.append(f"    Period:           {format_local_time(r['period_start'], display_tz)} "
                          f"-> {format_local_time(r['period_end'], display_tz)}"
                          f"{' (in progress)' if not r['complete'] else ''}")
        if r["coverage_status"] == traffic_analytics.COVERAGE_PARTIAL:
            lines.append(f"    {style.YELLOW}Partial coverage: {r['coverage_note']}{style.RESET}")
    lines.append(f"\n  {style.GRAY}Decimal (SI) byte units. Week starts Monday. Jalali months use "
                 f"the same calendar-boundary logic as this menu's date displays. These are HOST "
                 f"interface totals -- a separate accounting system from Virtualizor VPS bandwidth "
                 f"usage (see VPS inventory).{style.RESET}")
    return "\n".join(lines)


def action_view_traffic_analytics(style: Style):
    settings = hostnet_sync.load_settings(renewal_cli.CONFIG_DIR)
    interface = settings.get("interface")
    tz = load_display_tz(renewal_cli.CONFIG_DIR)
    if not interface:
        print(f"{style.YELLOW}No interface configured yet -- use 'Configure host network "
              f"monitoring interface' first.{style.RESET}")
        return
    conn = hostnet.open_db(os.path.join(renewal_cli.STATE_DIR, "hostnet.sqlite3"))
    bundle = traffic_analytics.all_periods(conn, interface, tz_name=tz)
    print(render_traffic_analytics_report(bundle, style, display_tz=tz))


def _emergency_policy_db_path() -> str:
    return os.path.join(renewal_cli.STATE_DIR, "emergency_policy.sqlite3")


def action_configure_exhausted_bandwidth_policy(style: Style):
    """Configures the v1.8.0 exhausted-bandwidth-with-no-grant-due policy (see
    emergency_policy.py). SAFETY: this ONLY writes a local settings file read by the
    (separately invoked, read-only-toward-Virtualizor) 'Check exhausted VPS bandwidth'
    action below -- it never itself changes a customer quota, and the default remains
    DISABLED (identical to pre-v1.8.0 behavior) until the operator explicitly changes it
    here."""
    current = emp.load_policy_settings(renewal_cli.CONFIG_DIR)
    print(f"Current mode: {current.mode}")
    if current.mode == emp.MODE_EMERGENCY_GRANT:
        print(f"  Emergency grant amount: {current.emergency_grant_amount_gb} GB")
        print(f"  Cooldown: {current.cooldown_hours} hours")
        print(f"  Max grants/month: {current.max_grants_per_month}")
    print(f"\nModes: [{emp.MODE_DISABLED}] no automatic action (default/current pre-v1.8.0 "
          f"behavior), [{emp.MODE_EMERGENCY_GRANT}] propose a small rate-limited top-up, "
          f"[{emp.MODE_MANUAL_REVIEW}] queue for human review, never auto-grant.")
    raw_mode = input(f"New mode [{current.mode}]: ").strip() or current.mode
    kwargs = {"mode": raw_mode}
    if raw_mode == emp.MODE_EMERGENCY_GRANT:
        amount_raw = input(f"Emergency grant amount in GB "
                            f"[{current.emergency_grant_amount_gb}]: ").strip()
        cooldown_raw = input(f"Cooldown hours between grants for the same VPS "
                              f"[{current.cooldown_hours}]: ").strip()
        max_raw = input(f"Maximum grants per VPS per calendar month "
                         f"[{current.max_grants_per_month}]: ").strip()
        kwargs["emergency_grant_amount_gb"] = Decimal(amount_raw) if amount_raw else current.emergency_grant_amount_gb
        kwargs["cooldown_hours"] = int(cooldown_raw) if cooldown_raw else current.cooldown_hours
        kwargs["max_grants_per_month"] = int(max_raw) if max_raw else current.max_grants_per_month
    try:
        new_policy = emp.ExhaustedBandwidthPolicy(**kwargs)
    except ValueError as e:
        print(f"Rejected: {e}")
        return
    if not _confirm(f"Save exhausted-bandwidth policy as mode={new_policy.mode}?"):
        print("Cancelled.")
        return
    emp.save_policy_settings(renewal_cli.CONFIG_DIR, new_policy)
    print(f"Saved. Mode is now: {new_policy.mode}. This does NOT retroactively apply to any "
          f"already-queued review or already-proposed grant, and does NOT itself change any "
          f"customer quota -- see 'Check exhausted VPS bandwidth' to evaluate the current "
          f"fleet against this policy.")


def action_check_exhausted_bandwidth(style: Style):
    """Evaluates every VPS in the EXISTING, already-synced local inventory cache (inv.
    latest_records -- populated by the regular, independent inventory-sync timer; this
    action makes NO Virtualizor API call of its own) against the configured exhausted-
    bandwidth policy. Writes only to emergency_policy.sqlite3 (a local decision-tracking
    database, separate from both the renewal ledger and the inventory cache) -- never a
    customer quota."""
    policy = emp.load_policy_settings(renewal_cli.CONFIG_DIR)
    if policy.mode == emp.MODE_DISABLED:
        print(f"{style.GRAY}Exhausted-bandwidth policy is disabled -- nothing to check. "
              f"Use 'Configure exhausted-bandwidth policy' to enable it.{style.RESET}")
        return
    conn_inv = inv.open_db(os.path.join(renewal_cli.STATE_DIR, "inventory.sqlite3"))
    records = inv.latest_records(conn_inv, "self")
    if not records:
        print(f"{style.YELLOW}No inventory records available yet -- run an inventory sync "
              f"first.{style.RESET}")
        return
    conn_ep = emp.open_db(_emergency_policy_db_path())
    result = emp.check_fleet_exhaustion(conn_ep, records, policy)
    for item in result["actionable"]:
        print(f"  VPS {item['vpsid']} ({item['hostname']}): {item['result']}")
    print(f"\nChecked {result['total_checked']} VPS record(s) against mode={policy.mode}.")
    for label, count in sorted(result["counts"].items()):
        print(f"  {label}: {count}")


def action_view_manual_review_queue(style: Style):
    conn = emp.open_db(_emergency_policy_db_path())
    pending = emp.list_pending_reviews(conn)
    tz = load_display_tz(renewal_cli.CONFIG_DIR)
    if not pending:
        print(f"{style.GRAY}No pending manual-review items.{style.RESET}")
        return
    for item in pending:
        print(f"  [{item['id']}] VPS {item['vpsid']} -- {item['status']} -- "
              f"detected {format_local_time(item['detected_at'], tz)}")
        print(f"      Reason: {item['reason']}")
    choice = input("\nEnter an id to acknowledge/resolve, or blank to go back: ").strip()
    if not choice:
        return
    try:
        review_id = int(choice)
    except ValueError:
        print("Invalid id.")
        return
    action = input("[a]cknowledge or [r]esolve? ").strip().lower()
    if action == "a":
        who = input("Your admin identifier: ").strip() or "unknown"
        emp.acknowledge_review(conn, review_id, acknowledged_by=who)
        print("Acknowledged.")
    elif action == "r":
        notes = input("Resolution notes: ").strip()
        emp.resolve_review(conn, review_id, resolution_notes=notes)
        print("Resolved.")
    else:
        print("Cancelled.")


def action_view_emergency_grants(style: Style):
    """Views PROPOSED emergency grants and, as an explicit operator-initiated action,
    offers to apply ONE of them via emergency_policy.apply_proposed_grant -- which reuses
    writer.py's existing WRITE_APPROVED-gated, idempotent apply path UNCHANGED, plus a
    SEPARATE EMERGENCY_GRANTS_APPROVED marker this feature alone requires. Mirrors
    renewal_cli.cmd_apply's own interactive confirmation shape (type-APPLY + live-typed
    credentials) -- never a shortcut around either gate."""
    conn_ep = emp.open_db(_emergency_policy_db_path())
    proposed = emp.list_proposed_grants(conn_ep)
    tz = load_display_tz(renewal_cli.CONFIG_DIR)
    if not proposed:
        print(f"{style.GRAY}No proposed emergency grants.{style.RESET}")
        return
    for item in proposed:
        print(f"  [{item['id']}] VPS {item['vpsid']} -- {item['amount_gb']} GB -- "
              f"detected {format_local_time(item['detected_at'], tz)}")

    if not emp.is_emergency_grants_approved(renewal_cli.CONFIG_DIR):
        print(f"\n{style.YELLOW}Applying emergency grants is blocked: "
              f"{emp.emergency_grants_approval_path(renewal_cli.CONFIG_DIR)} does not exist. "
              f"WRITE_APPROVED alone is never sufficient for this feature.{style.RESET}")
        return

    choice = input("\nEnter a grant id to apply, or blank to go back: ").strip()
    if not choice:
        return
    try:
        grant_id = int(choice)
    except ValueError:
        print("Invalid id.")
        return
    row = next((g for g in proposed if g["id"] == grant_id), None)
    if row is None:
        print("That id is not in the PROPOSED list above.")
        return

    confirm_text = input(f"About to WRITE +{row['amount_gb']} GB to VPS {row['vpsid']}'s live "
                          f"quota on production Virtualizor. Type EXACTLY 'APPLY' to proceed, "
                          f"anything else cancels: ")
    if confirm_text != "APPLY":
        print("Cancelled.")
        return

    import getpass
    import local_source as ls
    import writer as writer_mod
    node_id = input("Node id [self]: ").strip() or "self"
    node = next((n for n in nodes_mod.load_nodes(renewal_cli._node_config_path())
                 if n.node_id == node_id), None)
    if node is None:
        print(f"Unknown node: {node_id}")
        return
    base_url = input("Virtualizor admin API base URL (e.g. https://host:4085/index.php): ").strip()
    api_key = getpass.getpass("Admin API key: ")
    api_pass = getpass.getpass("Admin API password: ")
    creds = writer_mod.ApiCredentials(base_url=base_url, api_key=api_key, api_pass=api_pass)

    conn_ledger = sm.open_db(node.db_path(renewal_cli.STATE_DIR))
    result = emp.apply_proposed_grant(
        conn_ep, conn_ledger, grant_id, node_id, row["vpsid"], creds,
        renewal_cli.CONFIG_DIR, renewal_cli.WRITE_APPROVAL_MARKER,
        read_live_quota_fn=lambda v: ls.fetch_single_vps_quota(v),
    )
    conn_ledger.close()
    print(f"Result: {result}")
    if result.get("status") != "APPLIED":
        print(f"{style.YELLOW}Not confirmed as applied -- the grant remains PROPOSED. See "
              f"`resolve-operation` if a ledger operation was created but is stuck.{style.RESET}")


def _activate_or_deactivate_persistent_service(style: Style, service_name: str, enabled: bool,
                                                  run_command_hint: str) -> None:
    """v1.10.11: real systemd activation for the optional long-running-daemon modules
    (Telegram bot, Web Control Center, relay worker, remote agent) -- the persistent-
    service counterpart of action_configure_backup_schedule's v1.10.10 fix. These units
    have Type=simple/Restart=always and NO paired timer (see renewal_cli.py's
    TELEGRAM_BOT_SERVICE_UNIT_TEMPLATE and siblings), so `systemctl enable --now` on the
    service itself -- not a timer -- is the correct real-activation step (see
    service_activation.install_and_enable_persistent_service's docstring). Always
    VERIFIES via systemctl before claiming success, same discipline as the backup-timer
    fix: never report 'saved' as if it meant 'running'."""
    import service_activation as sa
    if enabled:
        if os.geteuid() != 0:
            print(f"{style.YELLOW}Saved, but activating the real systemd service requires "
                  f"root -- re-run as root (or sudo) to actually enable it, or start it "
                  f"yourself with `{run_command_hint}`. Until then this is config-only and "
                  f"nothing is running.{style.RESET}")
            return
        result = sa.install_and_enable_persistent_service(renewal_cli.SYSTEMD_OUT_DIR, service_name)
        if not result["ok"]:
            print(f"{style.RED}FAILED to activate {service_name}:{style.RESET}")
            for p in result["problems"]:
                print(f"  - {p}")
            print(f"Settings were saved, but it is NOT actually running. You can also start "
                  f"it manually with `{run_command_hint}`.")
            return
        status = sa.verify_persistent_service_status(service_name)
        if status["is_enabled"] != "enabled" or status["is_active"] != "active":
            print(f"{style.RED}Activation command succeeded but verification shows "
                  f"{service_name} is not genuinely enabled/active (enabled="
                  f"{status['is_enabled']}, active={status['is_active']}) -- treating this "
                  f"as FAILED, not success.{style.RESET}")
            return
        print(f"Saved AND activated: {service_name} is enabled and running (verified via "
              f"systemctl, not just a generated template).")
    else:
        result = sa.disable_and_remove_persistent_service(service_name)
        if not result["ok"]:
            print(f"{style.RED}FAILED to disable {service_name}:{style.RESET}")
            for p in result["problems"]:
                print(f"  - {p}")
            return
        print(f"Saved. {service_name} stopped and disabled.")


def action_configure_telegram_bot(style: Style):
    """Configures the optional Telegram bot (v1.8.0 Part 3) -- DISABLED and DIRECT mode by
    default, exactly matching the required defaults. This action only writes local settings/
    secrets files; it never starts a bot process (the long-polling loop is not yet
    implemented, see docs/DEVELOPMENT_PROGRESS.md) and never sends a real Telegram message
    unless the operator explicitly runs the connectivity test below."""
    import telegram_bot as tbot
    settings = tgc.load_telegram_settings(renewal_cli.CONFIG_DIR)
    print(f"Enabled: {settings.enabled}")
    print(f"Connectivity mode: {settings.connectivity_mode}")
    print(f"Admins: {settings.admin_ids}  Viewers: {settings.viewer_ids}")

    raw_mode = input(f"Connectivity mode [{settings.connectivity_mode}] "
                      f"({'/'.join(tgc.VALID_CONNECTIVITY_MODES)}): ").strip() or settings.connectivity_mode
    admin_raw = input(f"Admin numeric Telegram IDs, comma-separated "
                       f"[{','.join(str(i) for i in settings.admin_ids)}]: ").strip()
    viewer_raw = input(f"Viewer numeric Telegram IDs, comma-separated "
                        f"[{','.join(str(i) for i in settings.viewer_ids)}]: ").strip()
    try:
        admin_ids = [int(x) for x in admin_raw.split(",") if x.strip()] if admin_raw else settings.admin_ids
        viewer_ids = [int(x) for x in viewer_raw.split(",") if x.strip()] if viewer_raw else settings.viewer_ids
    except ValueError:
        print("Rejected: admin/viewer IDs must be numeric Telegram user IDs, never usernames.")
        return

    kwargs = dict(connectivity_mode=raw_mode, admin_ids=admin_ids, viewer_ids=viewer_ids,
                  enabled=settings.enabled, socks5_host=settings.socks5_host,
                  socks5_port=settings.socks5_port, socks5_username=settings.socks5_username,
                  relay_host=settings.relay_host, relay_port=settings.relay_port,
                  relay_use_tls=settings.relay_use_tls, report_hour=settings.report_hour,
                  report_minute=settings.report_minute, report_timezone=settings.report_timezone)
    if raw_mode == tgc.MODE_SOCKS5:
        kwargs["socks5_host"] = input(f"SOCKS5 proxy host [{settings.socks5_host or ''}]: ").strip() \
            or settings.socks5_host
        port_raw = input(f"SOCKS5 proxy port [{settings.socks5_port or ''}]: ").strip()
        kwargs["socks5_port"] = int(port_raw) if port_raw else settings.socks5_port
        kwargs["socks5_username"] = input(f"SOCKS5 username (blank for none) "
                                           f"[{settings.socks5_username or ''}]: ").strip() \
            or settings.socks5_username
    elif raw_mode == tgc.MODE_RELAY:
        kwargs["relay_host"] = input(f"Relay worker host [{settings.relay_host or ''}]: ").strip() \
            or settings.relay_host
        rport_raw = input(f"Relay worker port [{settings.relay_port or ''}]: ").strip()
        kwargs["relay_port"] = int(rport_raw) if rport_raw else settings.relay_port
        tls_raw = input(f"Use TLS (https) to reach the relay worker? [Y/n] "
                         f"(currently {settings.relay_use_tls}): ").strip().lower()
        kwargs["relay_use_tls"] = (tls_raw != "n") if tls_raw else settings.relay_use_tls
        print(f"{style.GRAY}The relay worker must be separately enrolled/enabled on its own "
              f"host via 'Configure Relay Worker' there -- this host never runs it.{style.RESET}")

    try:
        new_settings = tgc.TelegramSettings(**kwargs)
    except ValueError as e:
        print(f"Rejected: {e}")
        return

    enable_raw = input(f"Enable the bot module now? [y/N] (enabled={settings.enabled}): ").strip().lower()
    new_settings.enabled = enable_raw == "y"

    reports_raw = input(f"Enable scheduled daily reports? [y/N] "
                         f"(currently {settings.reports_enabled}): ").strip().lower()
    reports_enabled = reports_raw == "y"
    report_hour, report_minute, report_timezone = (settings.report_hour, settings.report_minute,
                                                     settings.report_timezone)
    if reports_enabled:
        hour_raw = input(f"Report hour (0-23) [{report_hour}]: ").strip()
        minute_raw = input(f"Report minute (0-59) [{report_minute}]: ").strip()
        tz_raw = input(f"Report timezone [{report_timezone}]: ").strip()
        try:
            report_hour = int(hour_raw) if hour_raw else report_hour
            report_minute = int(minute_raw) if minute_raw else report_minute
            report_timezone = tz_raw or report_timezone
        except ValueError:
            print("Rejected: report hour/minute must be numeric.")
            return
        print(f"{style.GRAY}Reports are checked once per Telegram polling-loop iteration -- "
              f"no new systemd timer is created for this.{style.RESET}")
    try:
        new_settings = tgc.TelegramSettings(
            enabled=new_settings.enabled, connectivity_mode=new_settings.connectivity_mode,
            admin_ids=new_settings.admin_ids, viewer_ids=new_settings.viewer_ids,
            socks5_host=new_settings.socks5_host, socks5_port=new_settings.socks5_port,
            socks5_username=new_settings.socks5_username, relay_host=new_settings.relay_host,
            relay_port=new_settings.relay_port, relay_use_tls=new_settings.relay_use_tls,
            report_hour=report_hour, report_minute=report_minute,
            report_timezone=report_timezone, reports_enabled=reports_enabled)
    except ValueError as e:
        print(f"Rejected: {e}")
        return

    import getpass
    secrets_path = tgc.default_secrets_path(renewal_cli.CONFIG_DIR)
    set_token = input("Set/update the bot token now? [y/N]: ").strip().lower() == "y"
    if set_token:
        token = getpass.getpass("Bot token (never echoed, never stored in plain settings): ")
        socks5_password = None
        if new_settings.connectivity_mode == tgc.MODE_SOCKS5 and new_settings.socks5_username:
            socks5_password = getpass.getpass("SOCKS5 proxy password: ")
        relay_shared_secret = None
        if new_settings.connectivity_mode == tgc.MODE_RELAY:
            relay_shared_secret = getpass.getpass(
                "Relay shared secret (must match what was enrolled on the relay worker host): ")
        tgc.store_telegram_secrets(secrets_path, bot_token=token, socks5_password=socks5_password,
                                    relay_shared_secret=relay_shared_secret)
        print(f"Secrets stored at {secrets_path} (0600 permissions).")

    if not _confirm("Save these Telegram bot settings?"):
        print("Cancelled.")
        return
    tgc.save_telegram_settings(renewal_cli.CONFIG_DIR, new_settings)
    print("Saved.")
    _activate_or_deactivate_persistent_service(
        style, "virt-renewal-telegram-bot.service", new_settings.enabled,
        "tixo-renewal telegram-bot-run")

    if _confirm("Run a connectivity test now? (sends a real getMe call to Telegram)"):
        try:
            secrets = tgc.load_telegram_secrets(secrets_path)
        except (FileNotFoundError, tgc.TelegramConfigSecurityError) as e:
            print(f"Cannot test: {e}")
            return
        try:
            transport = tbot.build_transport(new_settings, secrets)
        except ValueError as e:
            print(f"Cannot build transport: {e}")
            return
        result = tbot.test_transport_connectivity(transport)
        print(f"Connectivity test: {'OK' if result['ok'] else 'FAILED'} -- {result['detail']}")


def action_configure_web(style: Style):
    """Configures the optional Web Control Center -- DISABLED and localhost-only by
    default, exactly matching the required defaults. Never starts a server process from
    here (see renewal_cli.py's `web-run`); only writes settings/creates the first admin
    user, same safety shape as the Telegram bot's configuration screen."""
    import web_auth as wa
    settings = wcfg.load_web_settings(renewal_cli.CONFIG_DIR)
    print(f"Enabled: {settings.enabled}")
    print(f"Bind: {settings.bind_host}:{settings.bind_port}")

    host_raw = input(f"Bind host [{settings.bind_host}] (127.0.0.1 = local only, "
                      f"0.0.0.0 = all interfaces -- never do this without a reverse proxy/TLS "
                      f"in front): ").strip() or settings.bind_host
    port_raw = input(f"Bind port [{settings.bind_port}]: ").strip()
    lang_raw = input(f"Default language [{settings.default_language}] "
                      f"({'/'.join(wcfg.VALID_LANGUAGES)}): ").strip() or settings.default_language
    theme_raw = input(f"Default theme [{settings.default_theme}] "
                       f"({'/'.join(wcfg.VALID_THEMES)}): ").strip() or settings.default_theme
    bind_port = int(port_raw) if port_raw else settings.bind_port

    domain_raw = input(f"Domain/subdomain for this Web UI, blank for IP-based access "
                        f"[{settings.domain or ''}]: ").strip() or settings.domain

    import installer as inst
    tls_cert_path, tls_key_path = settings.tls_cert_path, settings.tls_key_path
    https_raw = input(f"Configure HTTPS now with manual certificate paths? [y/N]: ").strip().lower()
    if https_raw == "y":
        cert_raw = input(f"Path to certificate (.pem/.crt) [{tls_cert_path or ''}]: ").strip() \
            or tls_cert_path
        key_raw = input(f"Path to private key (.pem/.key) [{tls_key_path or ''}]: ").strip() \
            or tls_key_path
        report = inst.validate_https_prerequisites(cert_raw, key_raw, host_raw, bind_port)
        if not report["ok"]:
            print(f"{style.RED}HTTPS prerequisites NOT satisfied:{style.RESET}")
            for problem in report["problems"]:
                print(f"  - {problem}")
            print("Settings will be saved WITHOUT TLS cert/key paths -- fix the above and "
                  "re-run this screen.")
        else:
            tls_cert_path, tls_key_path = cert_raw, key_raw
            print(f"{style.GREEN}HTTPS prerequisites satisfied.{style.RESET}")
    elif not inst.check_port_available(host_raw, bind_port):
        print(f"{style.YELLOW}NOTE: port {bind_port} on {host_raw} is currently in use by "
              f"something else -- the Web Control Center will fail to bind until that is "
              f"resolved or a different port is chosen.{style.RESET}")

    try:
        new_settings = wcfg.WebSettings(
            enabled=settings.enabled, bind_host=host_raw, bind_port=bind_port,
            domain=domain_raw, tls_cert_path=tls_cert_path,
            tls_key_path=tls_key_path, default_language=lang_raw,
            default_theme=theme_raw)
    except ValueError as e:
        print(f"Rejected: {e}")
        return

    enable_raw = input(f"Enable the Web Control Center now? [y/N] "
                        f"(enabled={settings.enabled}): ").strip().lower()
    new_settings.enabled = enable_raw == "y"

    existing_users = wa.list_users(renewal_cli.CONFIG_DIR)
    if not existing_users:
        print("\nNo Web admin user exists yet.")
        if _confirm("Create the first admin user now?"):
            username = input("Admin username: ").strip()
            import getpass
            password = getpass.getpass("Admin password (never echoed): ")
            try:
                wa.create_user(renewal_cli.CONFIG_DIR, username, password, role=wa.ROLE_ADMIN)
                print(f"Admin user {username!r} created.")
            except ValueError as e:
                print(f"Rejected: {e}")
                return

    if not _confirm("Save these Web Control Center settings?"):
        print("Cancelled.")
        return
    wcfg.save_web_settings(renewal_cli.CONFIG_DIR, new_settings)
    print("Saved.")
    _activate_or_deactivate_persistent_service(
        style, "virt-renewal-web.service", new_settings.enabled, "tixo-renewal web-run")


def action_configure_relay_worker(style: Style):
    """Configures THIS host as a relay worker -- i.e. this screen is run on the separate VPS
    that CAN reach Telegram, never on the Iran-side host (which instead configures RELAY
    mode + relay_host/relay_port on its own 'Configure Telegram bot' screen). DISABLED by
    default. Never starts the worker process itself (see renewal_cli.py's
    `relay-worker-run`); only writes settings/secrets."""
    settings = tgc.load_relay_worker_settings(renewal_cli.CONFIG_DIR)
    print(f"Enabled: {settings.enabled}")
    print(f"Bind: {settings.bind_host}:{settings.bind_port}")

    host_raw = input(f"Bind host [{settings.bind_host}] (0.0.0.0 to accept the Iran-side "
                      f"host's connections -- put a firewall/TLS terminator in front): ").strip() \
        or settings.bind_host
    port_raw = input(f"Bind port [{settings.bind_port}]: ").strip()
    try:
        new_settings = tgc.RelayWorkerSettings(
            enabled=settings.enabled, bind_host=host_raw,
            bind_port=int(port_raw) if port_raw else settings.bind_port,
            max_envelope_age_seconds=settings.max_envelope_age_seconds)
    except ValueError as e:
        print(f"Rejected: {e}")
        return

    enable_raw = input(f"Enable the relay worker now? [y/N] "
                        f"(enabled={settings.enabled}): ").strip().lower()
    new_settings.enabled = enable_raw == "y"

    import getpass
    secrets_path = tgc.default_relay_worker_secrets_path(renewal_cli.CONFIG_DIR)
    set_secrets = input("Set/update the bot token + shared secret now? [y/N]: ").strip().lower() == "y"
    if set_secrets:
        token = getpass.getpass("Bot token (same token the Iran-side bot uses, never echoed): ")
        shared_secret = getpass.getpass(
            "Shared secret (must match what is stored on the Iran-side host, never echoed): ")
        tgc.store_relay_worker_secrets(secrets_path, bot_token=token, shared_secret=shared_secret)
        print(f"Secrets stored at {secrets_path} (0600 permissions).")

    if not _confirm("Save these relay worker settings?"):
        print("Cancelled.")
        return
    tgc.save_relay_worker_settings(renewal_cli.CONFIG_DIR, new_settings)
    print("Saved.")
    _activate_or_deactivate_persistent_service(
        style, "virt-renewal-relay-worker.service", new_settings.enabled,
        "tixo-renewal relay-worker-run")


def action_configure_remote_agent(style: Style):
    """Configures the optional, read-only remote management agent -- DISABLED and
    localhost-only by default. Runs ON this same host (local install mode is unaffected);
    lets a SEPARATE central management server query this host's status without ever
    receiving this host's Virtualizor API credentials. Never starts the process itself (see
    renewal_cli.py's `agent-run`); only writes settings/secrets."""
    import agent_config as ac
    settings = ac.load_agent_settings(renewal_cli.CONFIG_DIR)
    print(f"Enabled: {settings.enabled}")
    print(f"Bind: {settings.bind_host}:{settings.bind_port}")
    print(f"{style.GRAY}This agent is READ-ONLY -- it can never trigger a renewal, approve "
          f"an emergency grant, or rotate a credential. It speaks plain HTTP with "
          f"HMAC-authenticated envelopes (authentic + tamper-evident) but NOT transport "
          f"encryption -- put a TLS reverse proxy or VPN in front if binding beyond "
          f"127.0.0.1.{style.RESET}")

    host_raw = input(f"Bind host [{settings.bind_host}] (0.0.0.0 to accept a remote "
                      f"management server's connections): ").strip() or settings.bind_host
    port_raw = input(f"Bind port [{settings.bind_port}]: ").strip()
    try:
        new_settings = ac.AgentSettings(
            enabled=settings.enabled, bind_host=host_raw,
            bind_port=int(port_raw) if port_raw else settings.bind_port,
            max_envelope_age_seconds=settings.max_envelope_age_seconds)
    except ValueError as e:
        print(f"Rejected: {e}")
        return

    enable_raw = input(f"Enable the remote agent now? [y/N] "
                        f"(enabled={settings.enabled}): ").strip().lower()
    new_settings.enabled = enable_raw == "y"

    import getpass
    secrets_path = ac.default_secrets_path(renewal_cli.CONFIG_DIR)
    rotate = input("Set/rotate the shared secret now? [y/N]: ").strip().lower() == "y"
    if rotate:
        shared_secret = getpass.getpass(
            "Shared secret (must match what the management server is configured with, "
            "never echoed): ")
        ac.rotate_agent_secret(secrets_path, shared_secret)
        print(f"Secret stored at {secrets_path} (0600 permissions). Any management server "
              f"still using a previous secret will immediately stop being able to "
              f"authenticate until updated.")

    if not _confirm("Save these remote agent settings?"):
        print("Cancelled.")
        return
    ac.save_agent_settings(renewal_cli.CONFIG_DIR, new_settings)
    print("Saved.")
    _activate_or_deactivate_persistent_service(
        style, "virt-renewal-agent.service", new_settings.enabled, "tixo-renewal agent-run")


def action_configure_backup_schedule(style: Style):
    """Configures the optional scheduled-backup timer -- DISABLED by default. An unattended
    encrypted backup needs its passphrase available without an interactive prompt, so this
    screen is the ONLY place that passphrase is stored (0600-enforced, same discipline as
    every other secret).

    v1.10.10: a confirmed usability defect (reported after real operator use) -- this used
    to only ever write the systemd unit TEMPLATE and print manual cp/daemon-reload/enable
    instructions, exactly like install.sh's pre-v1.10.3 core-timer behavior did (see
    service_activation.py's module docstring for that same history). Now reuses the same
    install_and_enable_units()/disable_and_remove_units() real-activation helpers the core
    timers already use, and VERIFIES the result via systemctl before claiming success --
    never reports "saved" as if it meant "running."""
    import backup_config as bcfg
    settings = bcfg.load_backup_schedule_settings(renewal_cli.CONFIG_DIR)
    print(f"Enabled: {settings.enabled}")
    print(f"Interval: every {settings.interval_hours}h, keep last {settings.retention_keep}")
    print(f"Encrypt: {settings.encrypt}  Telegram delivery: {settings.telegram_delivery_enabled}")

    interval_raw = input(f"Backup interval in hours [{settings.interval_hours}]: ").strip()
    keep_raw = input(f"Retention -- keep last N archives [{settings.retention_keep}]: ").strip()
    encrypt_raw = input(f"Encrypt archives with GPG? [y/N] "
                         f"(currently {settings.encrypt}): ").strip().lower()
    encrypt = encrypt_raw == "y" if encrypt_raw else settings.encrypt

    telegram_delivery = settings.telegram_delivery_enabled
    if encrypt:
        deliver_raw = input(f"Also deliver each encrypted backup to Telegram admins? [y/N] "
                             f"(currently {telegram_delivery}): ").strip().lower()
        telegram_delivery = deliver_raw == "y" if deliver_raw else telegram_delivery
    elif settings.telegram_delivery_enabled:
        print(f"{style.YELLOW}Disabling encryption also disables Telegram delivery -- never "
              f"sends a plaintext backup.{style.RESET}")
        telegram_delivery = False

    try:
        new_settings = bcfg.BackupScheduleSettings(
            enabled=settings.enabled,
            interval_hours=int(interval_raw) if interval_raw else settings.interval_hours,
            retention_keep=int(keep_raw) if keep_raw else settings.retention_keep,
            encrypt=encrypt, telegram_delivery_enabled=telegram_delivery)
    except ValueError as e:
        print(f"Rejected: {e}")
        return

    if encrypt:
        import getpass
        set_pass = input("Set/update the backup encryption passphrase now? [y/N]: ").strip().lower() == "y"
        if set_pass:
            passphrase = getpass.getpass("Backup passphrase (never echoed): ")
            bcfg.store_backup_passphrase(bcfg.default_passphrase_path(renewal_cli.CONFIG_DIR),
                                           passphrase)
            print("Passphrase stored (0600 permissions).")
        elif not os.path.exists(bcfg.default_passphrase_path(renewal_cli.CONFIG_DIR)):
            print(f"{style.YELLOW}WARNING: encryption is enabled but no passphrase is stored "
                  f"yet -- the scheduled backup will fail until one is set.{style.RESET}")

    enable_raw = input(f"Enable the scheduled backup timer now? [y/N] "
                        f"(enabled={settings.enabled}): ").strip().lower()
    new_settings.enabled = enable_raw == "y" if enable_raw else settings.enabled

    if not _confirm("Save this backup schedule?"):
        print("Cancelled.")
        return
    bcfg.save_backup_schedule_settings(renewal_cli.CONFIG_DIR, new_settings)
    renewal_cli.write_backup_systemd_unit(new_settings.interval_hours)

    unit_pair = ("virt-renewal-backup.service", "virt-renewal-backup.timer")
    import service_activation as sa
    if new_settings.enabled:
        if os.geteuid() != 0:
            print(f"{style.YELLOW}Saved, but activating the real systemd timer requires "
                  f"root -- re-run as root (or sudo) to actually enable it. Until then "
                  f"this is config-only and no backup will run.{style.RESET}")
            return
        result = sa.install_and_enable_units(renewal_cli.SYSTEMD_OUT_DIR, [unit_pair])
        if not result["ok"]:
            print(f"{style.RED}FAILED to activate the backup timer:{style.RESET}")
            for p in result["problems"]:
                print(f"  - {p}")
            print("Settings were saved, but the scheduled backup is NOT actually running.")
            return
        status = sa.verify_units_status([unit_pair])[unit_pair[1]]
        if status["is_enabled"] != "enabled" or status["is_active"] not in ("active", "waiting"):
            print(f"{style.RED}Activation command succeeded but verification shows the "
                  f"timer is not genuinely enabled/active (enabled={status['is_enabled']}, "
                  f"active={status['is_active']}) -- treating this as FAILED, not "
                  f"success.{style.RESET}")
            return
        print(f"Saved AND activated: {unit_pair[1]} is enabled and running "
              f"(verified via systemctl, not just a generated template).")
    else:
        result = sa.disable_and_remove_units([unit_pair])
        if not result["ok"]:
            print(f"{style.RED}FAILED to disable the backup timer:{style.RESET}")
            for p in result["problems"]:
                print(f"  - {p}")
            return
        print("Saved. Scheduled backup timer stopped and disabled.")


MENU_ITEMS = [
    ("Install / Initial Setup", None),  # needs style, wired specially below
    ("Dashboard", None),  # needs style, wired specially below
    ("System & Virtualizor information", None),  # needs style, wired specially below
    ("Show all network interfaces (advanced)", None),  # needs style, wired specially below
    # v1.6.0: manual "Sync VPS inventory" removed from the main menu -- inventory now
    # refreshes automatically on its own systemd timer (virt-renewal-inventory-sync.timer,
    # configurable interval, entirely independent of the renewal engine's own timers). A
    # manual override ('r' refresh now) remains available from inside the inventory screen
    # itself for an operator who wants to force an immediate read-only check.
    ("View VPS inventory & analytics", None),  # needs style, wired specially below
    ("Configure/rotate Virtualizor API credentials", lambda: renewal_cli.cmd_store_credentials(
        argparse.Namespace(node=input("Node id: ").strip() or "self"))),
    ("Configure monthly gift (GB, 0 is valid)", action_configure_gift),
    ("Configure monitor/apply/notifier intervals", action_configure_intervals),
    ("Configure dashboard refresh interval & usage threshold", action_configure_dashboard_settings),
    ("Configure display timezone (default Asia/Tehran)", action_configure_timezone),
    ("Configure host network monitoring interface", action_configure_hostnet_interface),
    ("Host network traffic (live)", None),  # needs style, wired specially below
    ("Host network traffic analytics (historical)", None),  # needs style, wired specially below
    ("Configure exhausted-bandwidth policy", None),  # needs style, wired specially below
    ("Check exhausted VPS bandwidth", None),  # needs style, wired specially below
    ("Manual review queue", None),  # needs style, wired specially below
    ("Emergency grants (proposed)", None),  # needs style, wired specially below
    ("Configure Telegram bot (optional)", None),  # needs style, wired specially below
    ("Configure Web Control Center (optional)", None),  # needs style, wired specially below
    ("Configure Relay Worker (optional, run on a SEPARATE host)", None),  # wired specially below
    ("Configure Remote Agent (optional, read-only)", None),  # wired specially below
    ("Configure Backup Schedule (optional)", None),  # wired specially below
    ("Enable automatic renewal", lambda: action_toggle_auto_renewal(True)),
    ("Disable automatic renewal", lambda: action_toggle_auto_renewal(False)),
    ("View logs and renewal history", action_view_logs),
    ("Check for updates", action_check_updates),
    ("Backup", action_backup),
    ("Restore", action_restore),
    ("Uninstall", action_uninstall),
]


def render_main_menu(style: "Style") -> None:
    print(render_banner(style))
    print(f"{style.BOLD}{style.ACCENT}TixoCloud Control Center{style.GRAY} -- v{renewal_cli.VERSION}{style.RESET}")
    print(f"{style.GRAY}{'-' * 60}{style.RESET}")
    for i, (label, _) in enumerate(MENU_ITEMS, 1):
        print(f"  {style.ACCENT}{i:>2}{style.RESET}. {label}")
    print(f"{style.GRAY}{'-' * 60}{style.RESET}")
    print(f"  {style.ACCENT} 0{style.RESET}. Exit   {style.GRAY}(q also exits, h for help){style.RESET}")


def run_menu():
    """Real screen navigation (v1.5.0): the main menu is shown exactly once per visit, not
    reprinted after every action. Selecting a section clears the screen, shows ONLY that
    section under a breadcrumb title, and returns to a freshly redrawn main menu afterward --
    never stacking one screen's output under the previous one. Terminal clearing is only
    ever attempted when is_interactive() (checked once at entry and implicitly by every
    clear_screen() call) -- a noninteractive/piped session never receives a single control
    code. Ctrl+C at any point exits cleanly instead of a raw traceback."""
    style = Style(supports_color())
    if not is_interactive():
        print("Not an interactive terminal -- use `tixo-renewal --status` for automation, "
              "or run this in a real terminal for the management menu.")
        return 1
    try:
        while True:
            clear_screen()
            render_main_menu(style)
            choice = input("Choose an option: ").strip()
            if choice in ("0", "q", "Q"):
                clear_screen()
                return 0
            if choice.lower() == "h":
                input(f"\n{style.GRAY}Navigate by number. 0 or q exits. Dangerous actions "
                      f"(uninstall, restore) require an explicit typed confirmation. No "
                      f"credential is ever printed. Press Enter to continue.{style.RESET}")
                continue
            try:
                idx = int(choice) - 1
                label, fn = MENU_ITEMS[idx]
            except (ValueError, IndexError):
                input(f"{style.RED}Invalid choice. Press Enter to continue.{style.RESET}")
                continue

            clear_screen()
            print(f"{style.GRAY}TixoCloud Control Center{style.RESET} {style.ACCENT}>{style.RESET} "
                  f"{style.BOLD}{label}{style.RESET}")
            print(f"{style.GRAY}{'-' * 60}{style.RESET}\n")
            try:
                if label == "Dashboard":
                    action_dashboard(style)
                elif label == "Install / Initial Setup":
                    action_install(style)
                elif label == "System & Virtualizor information":
                    action_system_info(style)
                elif label == "Show all network interfaces (advanced)":
                    action_system_info_advanced(style)
                elif label == "View VPS inventory & analytics":
                    action_inventory_view(style)
                elif label == "Host network traffic (live)":
                    action_view_hostnet(style)
                elif label == "Host network traffic analytics (historical)":
                    action_view_traffic_analytics(style)
                elif label == "Configure exhausted-bandwidth policy":
                    action_configure_exhausted_bandwidth_policy(style)
                elif label == "Check exhausted VPS bandwidth":
                    action_check_exhausted_bandwidth(style)
                elif label == "Manual review queue":
                    action_view_manual_review_queue(style)
                elif label == "Emergency grants (proposed)":
                    action_view_emergency_grants(style)
                elif label == "Configure Telegram bot (optional)":
                    action_configure_telegram_bot(style)
                elif label == "Configure Web Control Center (optional)":
                    action_configure_web(style)
                elif label == "Configure Relay Worker (optional, run on a SEPARATE host)":
                    action_configure_relay_worker(style)
                elif label == "Configure Remote Agent (optional, read-only)":
                    action_configure_remote_agent(style)
                elif label == "Configure Backup Schedule (optional)":
                    action_configure_backup_schedule(style)
                elif label == "Enable automatic renewal":
                    action_toggle_auto_renewal(True, style)
                elif label == "Disable automatic renewal":
                    action_toggle_auto_renewal(False, style)
                elif label == "Check for updates":
                    action_check_updates(style)
                elif label == "Uninstall":
                    action_uninstall(style)
                else:
                    fn()
            except Exception as e:
                print(f"{style.RED}Error: {e}{style.RESET}")
            input(f"\n{style.GRAY}[0] Press Enter to return to the main menu{style.RESET}")
    except KeyboardInterrupt:
        clear_screen()
        print("\nExiting.")
        return 0


_MENU_ONLY_FLAGS = {"--status", "--version", "--cli"}


def _self_heal_global_wrapper() -> None:
    """Idempotent, best-effort: regenerates the global `tixo-renewal` wrapper on EVERY
    menu.py invocation, if this looks like a host-local install.

    Why this lives HERE and not only in installer.py/updater.py (v1.10.7/v1.10.8's prior,
    INCOMPLETE fixes): an upgrade is executed by the updater code that is ALREADY RUNNING
    at the moment the operator typed `update-apply` -- e.g. a real v1.10.6 install upgrading
    to v1.10.8 runs v1.10.6's OWN updater.py, in-process, which has no idea v1.10.8's
    updater.py contains a smarter post-update step. Any fix placed inside updater.py or
    installer.py can only help an upgrade that is ALREADY running code containing that fix
    -- never the upgrade that installs it for the first time. This is a bootstrap problem
    that no amount of fixing the NEW updater's logic can solve by itself (confirmed on IR1:
    v1.10.6 -> v1.10.8 completed successfully and VERSION correctly read "1.10.8", yet the
    wrapper -- last written at the original fresh install, untouched by either upgrade --
    was still the ancient unconditional `exec menu.py "$@"` form with no dispatch logic).

    What DOES reliably change on every single successful upgrade, regardless of which
    version's updater performed it, is lib/+bin/'s file-swap step -- that part has always
    worked (VERSION always ends up correct). So THIS file -- menu.py -- is always current
    code the moment it runs, even when invoked through an arbitrarily old, broken wrapper.
    Self-healing here, rather than depending on any updater ever having called
    write_global_wrapper(), means the wrapper repairs itself the very next time ANY command
    runs post-upgrade -- no dependency on the upgrade mechanism's own correctness at all."""
    install_dir = os.environ.get("TIXO_RENEWAL_INSTALL_DIR")
    if not install_dir:
        return
    try:
        import installer as _installer
        _installer.write_global_wrapper(install_dir)
    except Exception:
        pass  # never let self-healing block normal operation


def main():
    _self_heal_global_wrapper()
    if len(sys.argv) > 1 and sys.argv[1] not in _MENU_ONLY_FLAGS:
        # A real renewal_cli.py subcommand (e.g. "doctor", "status", "readiness") reached
        # menu.py -- this happens whenever the global wrapper is stale (pre-v1.10.8, or any
        # future version whose upgrade hit the same bootstrap problem _self_heal_global_
        # wrapper's docstring explains) and unconditionally exec'd menu.py for every
        # argument. Dispatch straight to the real CLI instead of silently opening the
        # interactive menu -- the single most-reported symptom of this entire bug class.
        return renewal_cli.main()
    if "--status" in sys.argv:
        return renewal_cli.cmd_status(argparse.Namespace())
    if "--version" in sys.argv:
        print(renewal_cli.VERSION)
        return 0
    force_cli = "--cli" in sys.argv
    try:
        import tui_textual
    except Exception:
        tui_textual = None
    if tui_textual is not None and tui_textual.should_use_textual(
            force_cli=force_cli, is_interactive=is_interactive()):
        try:
            return tui_textual.run_textual_app(renewal_cli, sys.modules[__name__])
        except Exception as e:
            print(f"Textual UI failed to start ({e}) -- falling back to the lightweight "
                  f"CLI menu.")
    return run_menu()


if __name__ == "__main__":
    sys.exit(main())
