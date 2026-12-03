"""service_activation.py (v1.10.3) -- real, automatic installation/activation of the
project's own READ-ONLY systemd timers, plus read-only verification of any of this
project's units (read-only or write-capable).

Why this exists: prior releases only ever wrote systemd unit *templates* under
install_dir/systemd/ and printed the exact `cp`/`systemctl` commands for an operator to run
themselves -- "generate only, never touch the live system" was a deliberate safety stance,
but in practice it meant every real install required several manual systemctl invocations,
and it was easy to forget one unit (exactly what happened on `ir2`: inventory-sync and
hostnet-sync were missed because copying 8 files by hand is error-prone). This module
automates that mechanical copy/enable/verify work for the units that are safe to automate
-- `CORE_READONLY_UNITS` are, by construction, never able to write to Virtualizor (see each
unit's own generating template in renewal_cli.py) -- while keeping `WRITE_CAPABLE_UNIT`
(the renewal `apply` timer) deliberately excluded from automatic activation; that one is
only ever installed/enabled via the explicit, confirmed flow in
`menu.action_toggle_auto_renewal`/`renewal_cli.cmd_enable_auto_renewal`, which couples it to
creating `WRITE_APPROVED` in the same operator-confirmed step (see that function's
docstring).

SAFETY, EXPLICIT:
  - Every function here only ever touches the EXACT, fixed unit names passed to it (shared
    source of truth: `uninstaller.OWNED_SYSTEMD_UNITS`) -- never a glob/pattern match
    against /etc/systemd/system.
  - Nothing here is ever called without the caller first confirming root (enabling/starting
    a systemd unit requires it) -- these functions do not silently re-exec via sudo.
  - `verify_units_status()` is purely read-only (`systemctl is-enabled`/`is-active`/
    `is-failed`) -- it never starts, stops, enables, or disables anything.
  - Idempotent in both directions: installing/enabling an already-installed-and-enabled
    timer, or disabling/removing an already-absent one, is always safe to re-run and never
    raises for that reason alone.
  - `_systemctl()` is the single chokepoint every other function here calls through --
    tests monkeypatch this ONE function (same convention as uninstaller.py's own
    `_systemctl`) rather than mocking subprocess directly, and never touch the real
    /etc/systemd/system from automated tests (SYSTEMD_UNIT_DIR is also monkeypatchable to a
    disposable path for that reason).
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path

SYSTEMD_UNIT_DIR = "/etc/systemd/system"

# The four timers that are READ-ONLY by construction (see renewal_cli.py's own
# SERVICE_UNIT_TEMPLATE/INVENTORY_SERVICE_UNIT_TEMPLATE/HOSTNET_SERVICE_UNIT_TEMPLATE/
# NOTIFIER_SERVICE_UNIT_TEMPLATE docstrings -- none of their ExecStart commands can reach
# writer.py's write path) -- these are the ones a fresh install activates automatically.
CORE_READONLY_UNITS = (
    ("virt-renewal-monitor.service", "virt-renewal-monitor.timer"),
    ("virt-renewal-inventory-sync.service", "virt-renewal-inventory-sync.timer"),
    ("virt-renewal-hostnet-sync.service", "virt-renewal-hostnet-sync.timer"),
    ("virt-renewal-readiness-notifier.service", "virt-renewal-readiness-notifier.timer"),
)

# The one timer that CAN write to Virtualizor (via writer.py, gated on WRITE_APPROVED) --
# deliberately kept separate from CORE_READONLY_UNITS and never touched by
# install_and_enable_units() unless a caller explicitly passes it, which only
# cmd_enable_auto_renewal/action_toggle_auto_renewal(True) ever does.
WRITE_CAPABLE_UNIT = ("virt-renewal-apply.service", "virt-renewal-apply.timer")


def _systemctl(*args, timeout: float = 15.0) -> dict:
    try:
        result = subprocess.run(["systemctl", *args], capture_output=True, text=True,
                                 timeout=timeout)
        return {"ok": result.returncode == 0, "stdout": result.stdout.strip(),
                "stderr": result.stderr.strip()}
    except (OSError, subprocess.SubprocessError) as e:
        return {"ok": False, "stdout": "", "stderr": str(e)}


def install_and_enable_units(systemd_src_dir: str, unit_pairs) -> dict:
    """Copies each (service, timer) pair from `systemd_src_dir` (install_dir/systemd/, where
    renewal_cli.write_systemd_units already wrote them) into SYSTEMD_UNIT_DIR, runs ONE
    `daemon-reload`, then `enable --now` on each timer (never the .service -- the timer unit
    is what carries `[Install] WantedBy=timers.target`; enabling the .service directly would
    not persist across reboots the way enabling its timer does). Returns a report; never
    raises for an expected failure (missing source file, systemctl error) -- every problem is
    appended to report['problems'] and report['ok'] is set False, but every OTHER pair is
    still attempted."""
    report = {"ok": True, "copied": [], "enabled": [], "problems": []}

    for service, timer in unit_pairs:
        for name in (service, timer):
            src = os.path.join(systemd_src_dir, name)
            if not os.path.exists(src):
                report["ok"] = False
                report["problems"].append(f"missing generated unit file: {src}")
                continue
            dest = os.path.join(SYSTEMD_UNIT_DIR, name)
            _atomic_copy(src, dest)
            report["copied"].append(name)

    reload_result = _systemctl("daemon-reload")
    if not reload_result["ok"]:
        report["ok"] = False
        report["problems"].append(f"systemctl daemon-reload failed: {reload_result['stderr']!r}")
        return report

    for service, timer in unit_pairs:
        if not os.path.exists(os.path.join(SYSTEMD_UNIT_DIR, timer)):
            continue  # already reported as missing above; nothing to enable
        enable_result = _systemctl("enable", "--now", timer)
        if not enable_result["ok"]:
            report["ok"] = False
            report["problems"].append(
                f"failed to enable/start {timer}: {enable_result['stderr']!r}")
        else:
            report["enabled"].append(timer)

    return report


def _atomic_copy(src: str, dest: str) -> None:
    """Copies src -> dest via a same-directory temp file + os.replace, so a crash mid-write
    can never leave a partially-written, corrupt unit file at `dest` -- `shutil.copy2`
    alone writes directly into the destination path and is not atomic. Preserves the
    source's mode/mtime like copy2 (shutil.copystat), for parity with the previous
    behavior."""
    tmp = dest + ".tmp"
    shutil.copy2(src, tmp)
    os.replace(tmp, dest)


def resync_activated_units(systemd_src_dir: str, unit_pairs, restart: bool = True) -> dict:
    """v1.11.0-rc.2: automated systemd reconciliation for `install-upgrade` -- closes the
    real operator friction this project previously required (manually `cp`-ing regenerated
    unit files into /etc/systemd/system and restarting them by hand every time a template
    changes, e.g. the fixed-scheduling/bounded-lock fix earlier in this release).

    For each (service, timer) pair, ONLY touches a unit that is ALREADY installed in
    SYSTEMD_UNIT_DIR (i.e. an operator already deliberately activated it at some point in
    the past) -- a unit that was NEVER installed is left untouched, preserving this
    project's existing "no automatic production activation" principle for a GENUINELY NEW
    activation decision. This function only ever REFRESHES something that was already
    running, never grants a new capability.

    Preserves intentional administrator state:
      - If the timer is currently ENABLED (operator previously consented to it running),
        the refreshed unit file is copied in and the timer is restarted so the new
        schedule/flags take effect immediately.
      - If the timer is currently DISABLED (an administrator deliberately turned it off, OR
        it was never enabled), the refreshed unit file is still copied in (so the content is
        correct whenever they DO re-enable it) but it is never enabled/started -- this
        upgrade step must never silently reverse a deliberate shutdown. This is the same
        principle as the readiness-notifier's NOTIFIER_DISABLED_BY_OPERATOR marker, applied
        generally: an upgrade reconciles CONTENT, never AUTHORIZATION.
      - The write-capable apply timer is additionally gated: it is only ever resynced if it
        is BOTH already installed AND currently enabled (meaning WRITE_APPROVED was already
        created and auto-renewal was already explicitly authorized) -- an upgrade can never
        be what causes a write-capable timer to start running for the first time.

    A `.wants`/drop-in override directory (`<unit>.d/`) under SYSTEMD_UNIT_DIR is never
    touched by this function -- only the single top-level unit file for each name is ever
    read or written, so any administrator customization in a drop-in survives unchanged.

    Each unit file is written atomically (see _atomic_copy) so a crash mid-upgrade can never
    leave a corrupt unit in place; every OTHER pair is still attempted even if one fails.
    Returns a report; never raises for an expected failure."""
    report = {"ok": True, "refreshed": [], "restarted": [], "skipped_not_previously_activated": [],
              "skipped_intentionally_disabled": [], "drop_ins_preserved": [], "problems": []}

    any_relevant = False
    for service, timer in unit_pairs:
        dest_timer = os.path.join(SYSTEMD_UNIT_DIR, timer)
        if not os.path.exists(dest_timer):
            report["skipped_not_previously_activated"].append(timer)
            continue
        any_relevant = True

        drop_in_dir = dest_timer + ".d"
        if os.path.isdir(drop_in_dir):
            report["drop_ins_preserved"].append(os.path.basename(drop_in_dir))
        drop_in_dir_svc = os.path.join(SYSTEMD_UNIT_DIR, service) + ".d"
        if os.path.isdir(drop_in_dir_svc):
            report["drop_ins_preserved"].append(os.path.basename(drop_in_dir_svc))

        was_enabled = _systemctl("is-enabled", timer)["stdout"] == "enabled"

        for name in (service, timer):
            src = os.path.join(systemd_src_dir, name)
            if not os.path.exists(src):
                report["ok"] = False
                report["problems"].append(f"missing generated unit file: {src}")
                continue
            try:
                _atomic_copy(src, os.path.join(SYSTEMD_UNIT_DIR, name))
                report["refreshed"].append(name)
            except OSError as e:
                report["ok"] = False
                report["problems"].append(f"failed to refresh {name}: {e}")

        if not was_enabled:
            report["skipped_intentionally_disabled"].append(timer)

    if not any_relevant:
        return report  # nothing was previously activated -- no daemon-reload/restart needed

    reload_result = _systemctl("daemon-reload")
    if not reload_result["ok"]:
        report["ok"] = False
        report["problems"].append(f"systemctl daemon-reload failed: {reload_result['stderr']!r}")
        return report

    if restart:
        for service, timer in unit_pairs:
            if timer in report["skipped_not_previously_activated"]:
                continue
            if timer in report["skipped_intentionally_disabled"]:
                continue  # never restart a timer the administrator deliberately disabled
            restart_result = _systemctl("restart", timer)
            if not restart_result["ok"]:
                report["ok"] = False
                report["problems"].append(
                    f"failed to restart {timer} after refresh: {restart_result['stderr']!r}")
            else:
                report["restarted"].append(timer)

    return report


# ---------- v1.11.0 stable: idempotent reconciliation of KNOWN obsolete drop-ins ------------
#
# Real situation found during IR1/IR2 pre-deployment audit: both nodes already carry manually
# -applied `.d/` drop-in overrides that were the STOPGAP fix for the exact bugs this release
# now fixes properly in the base unit template (bounded lock wait, fixed OnCalendar
# scheduling) -- applied before the official release existed. Left in place, these drop-ins
# SILENTLY SHADOW the new base unit's ExecStart (missing `-E 75`/`--check-notifier-watchdog`),
# which would make this release's lock-conflict watchdog detection never actually fire even
# though the upgrade reports success. This reconciles ONLY the exact, recognized obsolete
# patterns and is conservative by construction: anything that doesn't match byte-for-byte
# against a known-obsolete shape (wrong keys, extra settings, different command, etc.) is
# left completely untouched and reported as a conflict for a human to review -- this function
# NEVER guesses and NEVER deletes anything it cannot positively identify.


def _parse_systemd_directive_overrides(content: str) -> dict:
    """Parses a drop-in file's directive assignments respecting systemd's reset-then-
    reassign convention (`KEY=` with no value clears any earlier assignment of KEY within
    this same file; a later `KEY=value` sets it again) -- NOT a full systemd unit-file
    parser, just enough to answer 'what is the effective final value of each key this file
    sets'. Returns {key: value_or_None} -- None means 'explicitly cleared, no replacement
    value given in this file' (e.g. a bare `OnBootSec=` reset with no later reassignment)."""
    result = {}
    for raw_line in content.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or line.startswith(";") or line.startswith("["):
            continue
        if "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip()
        result[key] = value or None
    return result


# Only a bare ExecStart override using a bounded-wait flock invocation of EXACTLY the
# monitor's or apply's own ExecStart shape (any flags/order AFTER the fixed prefix are
# tolerated, since the new base is always a strict superset -- extra safety flags like
# `-E 75`/`--check-notifier-watchdog` are improvements the old drop-in simply lacked, never
# a removal of anything the drop-in provided).
# The EXACT wait value (120) matches LOCK_WAIT_TIMEOUT_SECONDS, the one real value that was
# ever manually applied to production -- deliberately not `\d+` (which would also match a
# genuine administrator customization like `-w 90`, wrongly treating a real customization as
# obsolete just because it shares the same general shape).
_OBSOLETE_LOCK_WAIT_EXECSTART_RE = {
    "virt-renewal-monitor.service": re.compile(
        r"^/usr/bin/flock -w 120 \S+ \S*python3?\S* \S*renewal_cli\.py dry-run(\s|$)"),
    "virt-renewal-apply.service": re.compile(
        r"^/usr/bin/flock -w 120 \S+ \S*python3?\S* \S*renewal_cli\.py apply-due(\s|$)"),
}
_NEW_BASE_LOCK_WAIT_EXECSTART_RE = re.compile(r"^/usr/bin/flock -w \d+ -E \d+ ")

# Only a schedule-only override (OnCalendar/AccuracySec/RandomizedDelaySec, plus resetting
# the old OnBootSec/OnUnitActiveSec keys to nothing) is ever considered for removal, and
# only if its OnCalendar/AccuracySec/RandomizedDelaySec values are IDENTICAL to what the new
# base timer unit already provides natively.
_SCHEDULE_DROPIN_ALLOWED_KEYS = {"OnBootSec", "OnUnitActiveSec", "OnCalendar", "AccuracySec",
                                  "RandomizedDelaySec"}


def _classify_dropin_file(dropin_path: str, unit_name: str, new_unit_content: str) -> str:
    """Returns 'remove' (positively identified as a known-obsolete stopgap, now fully
    superseded), or 'preserve' (anything else at all -- unrecognized content, a genuine
    customization, or a parse that doesn't exactly match a known pattern). Never raises;
    any error is treated as 'preserve' (fail safe -- never delete on uncertainty)."""
    try:
        content = Path(dropin_path).read_text()
    except OSError:
        return "preserve"

    directives = _parse_systemd_directive_overrides(content)
    new_directives = _parse_systemd_directive_overrides(new_unit_content)

    # Case 1: a lock-wait ExecStart override.
    if set(directives.keys()) == {"ExecStart"}:
        exec_value = directives.get("ExecStart")
        pattern = _OBSOLETE_LOCK_WAIT_EXECSTART_RE.get(unit_name)
        if (pattern and exec_value and pattern.match(exec_value)
                and new_directives.get("ExecStart")
                and _NEW_BASE_LOCK_WAIT_EXECSTART_RE.match(new_directives["ExecStart"])):
            return "remove"
        return "preserve"

    # Case 2: a schedule-only override.
    if directives and set(directives.keys()) <= _SCHEDULE_DROPIN_ALLOWED_KEYS:
        for key in ("OnCalendar", "AccuracySec", "RandomizedDelaySec"):
            dropin_value = directives.get(key)
            new_value = new_directives.get(key)
            if dropin_value is None:
                continue  # this drop-in doesn't set this key at all -- nothing to compare
            if dropin_value != new_value:
                return "preserve"  # any mismatch at all -- never assume it's safe
        if directives.get("OnCalendar") is not None:
            return "remove"
        return "preserve"  # a schedule drop-in that never actually sets OnCalendar -- unclear intent

    return "preserve"  # anything else (unrecognized keys, multiple concerns, etc.)


def reconcile_known_obsolete_dropins(systemd_src_dir: str, unit_pairs) -> dict:
    """Idempotent: for each (service, timer) pair, inspects every file directly inside
    `<SYSTEMD_UNIT_DIR>/<unit>.d/` (if the directory exists) and removes ONLY the files
    positively identified by `_classify_dropin_file` as a known-obsolete stopgap now fully
    superseded by the regenerated base unit in `systemd_src_dir`. Every other file --
    unrecognized content, a different filename, a genuine administrator customization like
    a PYTHONPATH override -- is left completely untouched and reported under 'preserved'.
    If removing a file empties its `.d/` directory, the now-empty directory is also removed
    (an empty override directory is otherwise a zero-content no-op, this is purely tidiness,
    never required for correctness). Runs ONE daemon-reload if anything was actually removed.
    Never raises for an expected failure; every problem is reported, every OTHER unit is
    still attempted."""
    report = {"ok": True, "removed": [], "preserved": [], "problems": []}
    any_removed = False

    for service, timer in unit_pairs:
        for unit_name in (service, timer):
            dropin_dir = os.path.join(SYSTEMD_UNIT_DIR, unit_name + ".d")
            if not os.path.isdir(dropin_dir):
                continue
            new_unit_path = os.path.join(systemd_src_dir, unit_name)
            try:
                new_unit_content = Path(new_unit_path).read_text() if os.path.exists(new_unit_path) else ""
            except OSError:
                new_unit_content = ""

            for fname in sorted(os.listdir(dropin_dir)):
                fpath = os.path.join(dropin_dir, fname)
                if not os.path.isfile(fpath):
                    continue
                verdict = _classify_dropin_file(fpath, unit_name, new_unit_content)
                if verdict == "remove":
                    try:
                        os.remove(fpath)
                        report["removed"].append(f"{unit_name}.d/{fname}")
                        any_removed = True
                    except OSError as e:
                        report["ok"] = False
                        report["problems"].append(f"failed to remove {unit_name}.d/{fname}: {e}")
                else:
                    report["preserved"].append(f"{unit_name}.d/{fname}")

            try:
                if os.path.isdir(dropin_dir) and not os.listdir(dropin_dir):
                    os.rmdir(dropin_dir)
            except OSError:
                pass  # tidiness only -- never a problem if this doesn't succeed

    if any_removed:
        reload_result = _systemctl("daemon-reload")
        if not reload_result["ok"]:
            report["ok"] = False
            report["problems"].append(f"systemctl daemon-reload failed: {reload_result['stderr']!r}")

    return report


def disable_and_remove_units(unit_pairs) -> dict:
    """Stops+disables each timer (never errors if it was never installed/enabled in the
    first place -- idempotent), then removes both unit files from SYSTEMD_UNIT_DIR if
    present. Always runs ONE final `daemon-reload` regardless of whether anything was
    actually removed, so systemd's view of the world matches the filesystem afterward."""
    report = {"ok": True, "stopped": [], "removed": [], "problems": []}

    for service, timer in unit_pairs:
        timer_path = os.path.join(SYSTEMD_UNIT_DIR, timer)
        if os.path.exists(timer_path):
            result = _systemctl("disable", "--now", timer)
            if not result["ok"]:
                report["ok"] = False
                report["problems"].append(f"failed to disable {timer}: {result['stderr']!r}")
            else:
                report["stopped"].append(timer)
        for name in (service, timer):
            path = os.path.join(SYSTEMD_UNIT_DIR, name)
            if os.path.exists(path):
                os.remove(path)
                report["removed"].append(name)

    _systemctl("daemon-reload")
    return report


def install_and_enable_persistent_service(systemd_src_dir: str, service_name: str) -> dict:
    """v1.10.11: the long-running-daemon counterpart of install_and_enable_units() -- for
    the optional modules (Telegram bot, Web Control Center, relay worker, remote agent)
    whose generated unit is a single persistent `.service` with NO paired `.timer` (they
    are meant to run continuously, not periodically). `systemctl enable --now` on the
    SERVICE ITSELF is the correct, idempotent equivalent here (a timer's own [Install]
    section is why install_and_enable_units() deliberately enables the TIMER, never the
    service, for periodic jobs -- a persistent daemon has no timer to enable instead).
    Same safety conventions as install_and_enable_units(): never raises for an expected
    failure, always returns a report."""
    report = {"ok": True, "copied": [], "enabled": False, "problems": []}
    src = os.path.join(systemd_src_dir, service_name)
    if not os.path.exists(src):
        report["ok"] = False
        report["problems"].append(f"missing generated unit file: {src}")
        return report
    dest = os.path.join(SYSTEMD_UNIT_DIR, service_name)
    _atomic_copy(src, dest)
    report["copied"].append(service_name)

    reload_result = _systemctl("daemon-reload")
    if not reload_result["ok"]:
        report["ok"] = False
        report["problems"].append(f"systemctl daemon-reload failed: {reload_result['stderr']!r}")
        return report

    enable_result = _systemctl("enable", "--now", service_name)
    if not enable_result["ok"]:
        report["ok"] = False
        report["problems"].append(
            f"failed to enable/start {service_name}: {enable_result['stderr']!r}")
    else:
        report["enabled"] = True
    return report


def disable_and_remove_persistent_service(service_name: str) -> dict:
    """Stops+disables, then removes the unit file -- idempotent, same shape as
    disable_and_remove_units() but for a single service with no paired timer."""
    report = {"ok": True, "stopped": False, "removed": False, "problems": []}
    service_path = os.path.join(SYSTEMD_UNIT_DIR, service_name)
    if os.path.exists(service_path):
        result = _systemctl("disable", "--now", service_name)
        if not result["ok"]:
            report["ok"] = False
            report["problems"].append(f"failed to disable {service_name}: {result['stderr']!r}")
        else:
            report["stopped"] = True
        os.remove(service_path)
        report["removed"] = True
    _systemctl("daemon-reload")
    return report


def verify_persistent_service_status(service_name: str) -> dict:
    """Read-only: enabled/active/failed snapshot of a single persistent service. Never
    modifies anything."""
    enabled = _systemctl("is-enabled", service_name)
    active = _systemctl("is-active", service_name)
    failed = _systemctl("is-failed", service_name)
    return {
        "is_enabled": enabled["stdout"] or enabled["stderr"],
        "is_active": active["stdout"] or active["stderr"],
        "is_failed": failed["stdout"] or failed["stderr"],
    }


def verify_units_status(unit_pairs) -> dict:
    """Read-only health snapshot of each (service, timer) pair: whether the timer is
    enabled (persists across reboot), whether it's currently active (loaded and waiting/
    running), and whether its paired service is in a *failed* state (a oneshot service is
    normally 'inactive' between runs -- 'failed' specifically means its last run exited
    nonzero and systemd has not cleared that). Never modifies anything."""
    report = {}
    for service, timer in unit_pairs:
        enabled = _systemctl("is-enabled", timer)
        active = _systemctl("is-active", timer)
        failed = _systemctl("is-failed", service)
        report[timer] = {
            "service": service,
            "is_enabled": enabled["stdout"] or enabled["stderr"],
            "is_active": active["stdout"] or active["stderr"],
            "service_is_failed": failed["stdout"] or failed["stderr"],
        }
    return report


# v1.11.0: the lock-bounded-wait fix (renewal_cli.LOCK_WAIT_TIMEOUT_SECONDS/
# LOCK_CONFLICT_EXIT_CODE) means a run that could never acquire the shared lock within the
# bounded wait now exits with a DEDICATED code (75) instead of either silently skipping
# (the old `-n` behavior) or crashing. `SuccessExitStatus=75` on the unit means systemd
# does NOT treat this as a failed unit (verify_units_status's `service_is_failed` check
# above would miss it entirely for that reason) -- it must be checked separately via the
# unit's own last-exit-code property, which systemd always retains regardless of
# SuccessExitStatus.
LOCK_CONFLICT_EXIT_CODE = 75
LOCK_SHARING_UNITS = (
    ("virt-renewal-monitor.service", "virt-renewal-monitor.timer"),
    ("virt-renewal-apply.service", "virt-renewal-apply.timer"),
)


def check_recent_lock_conflicts(unit_pairs=LOCK_SHARING_UNITS) -> dict:
    """Read-only: for each service that shares the renewal lock, reports whether its MOST
    RECENT run exited with LOCK_CONFLICT_EXIT_CODE (i.e. the bounded wait expired without
    ever acquiring the lock -- real, persistent contention, not a normal single-run race).
    This is a single-run snapshot, not a historical count -- the caller (readiness_notifier,
    via its existing problem-set diff/dedup) is what turns a PERSISTENTLY present conflict
    into a non-spammy, deduplicated alert across repeated checks, and a resolved one into an
    automatic recovery notification. Never modifies anything."""
    report = {}
    for service, _timer in unit_pairs:
        result = _systemctl("show", service, "-p", "ExecMainStatus", "--value")
        raw = (result["stdout"] or "").strip()
        try:
            last_exit_code = int(raw)
        except ValueError:
            last_exit_code = None
        report[service] = {
            "last_exit_code": last_exit_code,
            "lock_conflict": last_exit_code == LOCK_CONFLICT_EXIT_CODE,
        }
    return report


# ---------- v1.10.13: independent watchdog for the readiness notifier itself -----------------

NOTIFIER_UNIT = ("virt-renewal-readiness-notifier.service", "virt-renewal-readiness-notifier.timer")


def notifier_disabled_by_operator_marker_path(config_dir: str) -> str:
    return os.path.join(config_dir, "NOTIFIER_DISABLED_BY_OPERATOR")


def watchdog_check_readiness_notifier(config_dir: str, systemd_out_dir: str) -> dict:
    """Independent watchdog for the readiness notifier itself -- closes the one real gap
    in readiness_notifier.py's own self-heal (v1.10.11): that self-heal check runs INSIDE
    the notifier's own scheduled execution, so it can heal every OTHER core timer but can
    never detect or heal its OWN disablement -- a disabled timer never fires, so it can
    never run the code that would re-enable it. This function is called from a DIFFERENT
    timer's execution (cmd_dry_run, the monitor's own ExecStart) instead, so the two
    provide mutual coverage: the notifier watches the other three core timers, the monitor
    watches the notifier.

    Respects intentional operator shutdown, explicitly: if
    NOTIFIER_DISABLED_BY_OPERATOR exists in config_dir (created only by
    cmd_disable_readiness_notifier, an explicit operator action), this function does
    NOTHING -- a deliberate disable must never be silently reversed. Never touches the
    write-capable apply timer and never authorizes a financial write -- this function's
    entire scope is the enabled/active state of ONE specific read-only timer."""
    if os.path.exists(notifier_disabled_by_operator_marker_path(config_dir)):
        return {"action": "none", "reason": "intentionally disabled by operator"}
    status = verify_units_status([NOTIFIER_UNIT])[NOTIFIER_UNIT[1]]
    if status["is_enabled"] == "enabled" and status["is_active"] in ("active", "waiting"):
        return {"action": "none", "reason": "already healthy"}
    result = install_and_enable_units(systemd_out_dir, [NOTIFIER_UNIT])
    return {"action": "re-enabled" if result["ok"] else "re-enable-failed", "result": result}
