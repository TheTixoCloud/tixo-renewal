"""Tests for installer.py (v1.8.0 Part 17): detect/upgrade/repair/rollback/health-check,
port/HTTPS-prerequisite checks, and the explicit-trigger-only automatic certificate helper.
"""
import os
import socket
import sqlite3
import stat
import subprocess
import sys
from decimal import Decimal
from pathlib import Path

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "implementation"))

import backup as backup_mod
import installer
import nodes as nodes_mod
import renewal_cli


def argparse_namespace(**kwargs):
    import argparse
    return argparse.Namespace(**kwargs)


@pytest.fixture
def cli_env(tmp_path, monkeypatch):
    state_dir = str(tmp_path / "shadow-monitor-state")
    config_dir = str(tmp_path / "renewal-config")
    backup_dir = str(tmp_path / "backups")
    systemd_dir = str(tmp_path / "systemd")
    monkeypatch.setattr(renewal_cli, "STATE_DIR", state_dir)
    monkeypatch.setattr(renewal_cli, "CONFIG_DIR", config_dir)
    monkeypatch.setattr(renewal_cli, "BACKUP_DIR", backup_dir)
    monkeypatch.setattr(renewal_cli, "SYSTEMD_OUT_DIR", systemd_dir)
    monkeypatch.setattr(renewal_cli, "WRITE_APPROVAL_MARKER", os.path.join(config_dir, "WRITE_APPROVED"))
    monkeypatch.setattr(nodes_mod, "DEFAULT_CONFIG_PATH", os.path.join(config_dir, "nodes.json"))

    def fake_load_nodes(path=None):
        return [nodes_mod.NodeConfig("test-node", "root@203.0.113.1", "~/.ssh/fake", "test-node.sqlite3")]
    monkeypatch.setattr(renewal_cli.nodes_mod, "load_nodes", fake_load_nodes)
    return {"state_dir": state_dir, "config_dir": config_dir, "backup_dir": backup_dir}


# ---------- detect_installation_state ------------------------------------------------------------

def test_detect_fresh_install(tmp_path):
    config_dir = str(tmp_path / "config")
    state_dir = str(tmp_path / "state")
    os.makedirs(config_dir)
    os.makedirs(state_dir)
    result = installer.detect_installation_state(config_dir, state_dir)
    assert result["existing"] is False


def test_detect_existing_install_via_nodes_json(tmp_path):
    config_dir = str(tmp_path / "config")
    state_dir = str(tmp_path / "state")
    os.makedirs(config_dir)
    os.makedirs(state_dir)
    nodes_mod.write_default_config(os.path.join(config_dir, "nodes.json"))
    result = installer.detect_installation_state(config_dir, state_dir)
    assert result["existing"] is True
    assert result["has_nodes"] is True


def test_detect_existing_install_via_db_files(tmp_path):
    config_dir = str(tmp_path / "config")
    state_dir = str(tmp_path / "state")
    os.makedirs(config_dir)
    os.makedirs(state_dir)
    open(os.path.join(state_dir, "self.sqlite3"), "w").close()
    result = installer.detect_installation_state(config_dir, state_dir)
    assert result["existing"] is True
    assert result["db_files"] == ["self.sqlite3"]


# ---------- check_port_available ------------------------------------------------------------------

def test_check_port_available_true_for_unused_port():
    assert installer.check_port_available("127.0.0.1", 0) is True  # port 0 always "available" (OS-assigned)


def test_check_port_available_false_for_bound_port():
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.bind(("127.0.0.1", 0))
    s.listen(1)
    port = s.getsockname()[1]
    try:
        assert installer.check_port_available("127.0.0.1", port) is False
    finally:
        s.close()


# ---------- validate_https_prerequisites ----------------------------------------------------------

def _generate_self_signed_cert(tmp_path):
    cert_path = str(tmp_path / "cert.pem")
    key_path = str(tmp_path / "key.pem")
    subprocess.run(
        ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-keyout", key_path,
         "-out", cert_path, "-days", "1", "-nodes", "-subj", "/CN=localhost"],
        check=True, capture_output=True)
    return cert_path, key_path


def test_validate_https_prerequisites_ok_for_valid_cert(tmp_path):
    cert_path, key_path = _generate_self_signed_cert(tmp_path)
    result = installer.validate_https_prerequisites(cert_path, key_path, "127.0.0.1", 0)
    assert result["ok"] is True
    assert result["problems"] == []


def test_validate_https_prerequisites_missing_files(tmp_path):
    result = installer.validate_https_prerequisites(
        str(tmp_path / "nope-cert.pem"), str(tmp_path / "nope-key.pem"), "127.0.0.1", 0)
    assert result["ok"] is False
    assert any("not found" in p for p in result["problems"])


def test_validate_https_prerequisites_rejects_missing_pair(tmp_path):
    cert_path, _ = _generate_self_signed_cert(tmp_path)
    result = installer.validate_https_prerequisites(cert_path, None, "127.0.0.1", 0)
    assert result["ok"] is False


def test_validate_https_prerequisites_detects_port_conflict(tmp_path):
    cert_path, key_path = _generate_self_signed_cert(tmp_path)
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.bind(("127.0.0.1", 0))
    s.listen(1)
    port = s.getsockname()[1]
    try:
        result = installer.validate_https_prerequisites(cert_path, key_path, "127.0.0.1", port)
        assert result["ok"] is False
        assert any("already in use" in p for p in result["problems"])
    finally:
        s.close()


def test_validate_https_prerequisites_rejects_mismatched_pair(tmp_path):
    dir_a, dir_b = tmp_path / "a", tmp_path / "b"
    dir_a.mkdir()
    dir_b.mkdir()
    cert1, key1 = _generate_self_signed_cert(dir_a)
    cert2, key2 = _generate_self_signed_cert(dir_b)
    result = installer.validate_https_prerequisites(cert1, key2, "127.0.0.1", 0)
    assert result["ok"] is False


# ---------- request_automatic_certificate (explicit-trigger only) --------------------------------

def test_request_automatic_certificate_blocked_without_certbot(monkeypatch, tmp_path):
    monkeypatch.setattr(installer.shutil, "which", lambda name: None)
    result = installer.request_automatic_certificate("example.com", "ops@example.com",
                                                        str(tmp_path))
    assert result["ok"] is False
    assert result["attempted"] is False
    assert "certbot is not installed" in result["error"]


def test_request_automatic_certificate_blocked_on_port_80_conflict(monkeypatch, tmp_path):
    monkeypatch.setattr(installer.shutil, "which", lambda name: "/usr/bin/certbot")
    monkeypatch.setattr(installer, "check_port_available", lambda host, port: False)
    result = installer.request_automatic_certificate("example.com", "ops@example.com",
                                                        str(tmp_path))
    assert result["ok"] is False
    assert result["attempted"] is False
    assert "port 80" in result["error"]


def test_request_automatic_certificate_blocked_on_missing_webroot(monkeypatch, tmp_path):
    monkeypatch.setattr(installer.shutil, "which", lambda name: "/usr/bin/certbot")
    monkeypatch.setattr(installer, "check_port_available", lambda host, port: True)
    result = installer.request_automatic_certificate("example.com", "ops@example.com",
                                                        str(tmp_path / "nonexistent"))
    assert result["ok"] is False
    assert result["attempted"] is False


def test_request_automatic_certificate_attempts_via_injected_run_fn(monkeypatch, tmp_path):
    monkeypatch.setattr(installer.shutil, "which", lambda name: "/usr/bin/certbot")
    monkeypatch.setattr(installer, "check_port_available", lambda host, port: True)
    calls = []
    class _Result:
        returncode = 0
        stderr = ""
    def fake_run(cmd):
        calls.append(cmd)
        return _Result()
    result = installer.request_automatic_certificate("example.com", "ops@example.com",
                                                        str(tmp_path), run_fn=fake_run)
    assert result["ok"] is True
    assert result["attempted"] is True
    assert calls[0][0] == "/usr/bin/certbot"
    assert "example.com" in calls[0]


def test_request_automatic_certificate_reports_failure_from_run_fn(monkeypatch, tmp_path):
    monkeypatch.setattr(installer.shutil, "which", lambda name: "/usr/bin/certbot")
    monkeypatch.setattr(installer, "check_port_available", lambda host, port: True)
    class _Result:
        returncode = 1
        stderr = "challenge failed"
    result = installer.request_automatic_certificate("example.com", "ops@example.com",
                                                        str(tmp_path), run_fn=lambda cmd: _Result())
    assert result["ok"] is False
    assert result["attempted"] is True
    assert "challenge failed" in result["error"]


# ---------- upgrade / repair / rollback (requires a real install) --------------------------------

def test_upgrade_preserves_existing_nodes_json_edits(cli_env):
    renewal_cli.cmd_install(argparse_namespace())
    nodes_path = os.path.join(cli_env["config_dir"], "nodes.json")
    import json
    data = json.loads(open(nodes_path).read())
    data["nodes"][0]["node_id"] = "operator-renamed"
    open(nodes_path, "w").write(json.dumps(data))

    result = installer.upgrade(cli_env["config_dir"], cli_env["state_dir"], cli_env["backup_dir"])
    assert result["ok"] is True
    assert os.path.exists(result["backup"])

    reloaded = json.loads(open(nodes_path).read())
    assert reloaded["nodes"][0]["node_id"] == "operator-renamed"


def test_upgrade_creates_a_backup_archive_first(cli_env):
    renewal_cli.cmd_install(argparse_namespace())
    import backup as backup_mod
    assert backup_mod.list_backup_archives(cli_env["backup_dir"]) == []
    installer.upgrade(cli_env["config_dir"], cli_env["state_dir"], cli_env["backup_dir"])
    assert len(backup_mod.list_backup_archives(cli_env["backup_dir"])) == 1


def test_repair_recreates_missing_systemd_units(cli_env):
    renewal_cli.cmd_install(argparse_namespace())
    import shutil as _shutil
    _shutil.rmtree(renewal_cli.SYSTEMD_OUT_DIR)
    assert not os.path.exists(renewal_cli.SYSTEMD_OUT_DIR)

    result = installer.repair(cli_env["config_dir"], cli_env["state_dir"], cli_env["backup_dir"])
    assert result["ok"] is True
    assert os.path.exists(os.path.join(renewal_cli.SYSTEMD_OUT_DIR, "virt-renewal-monitor.service"))


def test_repair_fixes_loosened_secret_file_permissions(cli_env):
    renewal_cli.cmd_install(argparse_namespace())
    secrets_dir = os.path.join(cli_env["config_dir"], "telegram")
    os.makedirs(secrets_dir, exist_ok=True)
    secrets_path = os.path.join(secrets_dir, "secrets.json")
    with open(secrets_path, "w") as f:
        f.write("{}")
    os.chmod(secrets_path, 0o644)

    result = installer.repair(cli_env["config_dir"], cli_env["state_dir"], cli_env["backup_dir"])
    assert secrets_path in result["fixed_permissions"]
    assert stat.S_IMODE(os.stat(secrets_path).st_mode) == 0o600


def test_rollback_restores_from_backup_and_safety_copies_current_state(cli_env):
    renewal_cli.cmd_install(argparse_namespace())
    nodes_path = os.path.join(cli_env["config_dir"], "nodes.json")
    import json

    # Snapshot the "good" state.
    good_backup = installer.backup_before_change(cli_env["config_dir"], cli_env["state_dir"],
                                                    cli_env["backup_dir"], label="good")

    # Simulate a bad change.
    data = json.loads(open(nodes_path).read())
    data["nodes"][0]["node_id"] = "BROKEN"
    open(nodes_path, "w").write(json.dumps(data))

    result = installer.rollback(good_backup, cli_env["config_dir"], cli_env["state_dir"])
    assert "nodes.json" in result["restored_config"]
    assert result["safety_backup"] is not None

    restored = json.loads(open(nodes_path).read())
    assert restored["nodes"][0]["node_id"] != "BROKEN"


def test_rollback_refuses_corrupt_archive(cli_env, tmp_path):
    bad_archive = tmp_path / "bad.tar.gz"
    bad_archive.write_bytes(b"not a real archive")
    with pytest.raises(ValueError):
        installer.rollback(str(bad_archive), cli_env["config_dir"], cli_env["state_dir"])


# ---------- detect_legacy_bandwidth_automation (v1.10.5) -------------------------------------------
# Found during a real production audit (ir1/ir2, 2026-11-24): a standalone, pre-existing
# script-based bandwidth carry-over system was already installed via /etc/cron.d on both
# hosts. These tests use a disposable tmp_path as cron_dir -- NEVER the real /etc/cron.d.

def test_detect_legacy_bandwidth_automation_empty_dir_finds_nothing(tmp_path):
    result = installer.detect_legacy_bandwidth_automation(cron_dir=str(tmp_path))
    assert result == {"found_active": [], "found_disabled": [], "active_write_capable": False}


def test_detect_legacy_bandwidth_automation_missing_dir_finds_nothing(tmp_path):
    result = installer.detect_legacy_bandwidth_automation(cron_dir=str(tmp_path / "does-not-exist"))
    assert result == {"found_active": [], "found_disabled": [], "active_write_capable": False}


def test_detect_legacy_bandwidth_automation_ignores_unrelated_cron_files(tmp_path):
    (tmp_path / "logrotate").write_text("0 0 * * * root /usr/sbin/logrotate\n")
    (tmp_path / "certbot").write_text("0 */12 * * * root certbot renew\n")
    result = installer.detect_legacy_bandwidth_automation(cron_dir=str(tmp_path))
    assert result["found_active"] == []
    assert result["active_write_capable"] is False


def test_detect_legacy_bandwidth_automation_finds_readonly_monitor_as_non_write_capable(tmp_path):
    (tmp_path / "virt-carryover-monitor").write_text("*/5 * * * * root /root/virt-all-vps-check.py\n")
    (tmp_path / "virt-carryover-ledger").write_text("2-59/5 * * * * root /root/virt-carryover-ledger.py\n")
    (tmp_path / "virt-carryover-guard").write_text("4-59/5 * * * * root /root/virt-carryover-guard.py\n")
    result = installer.detect_legacy_bandwidth_automation(cron_dir=str(tmp_path))
    assert sorted(result["found_active"]) == [
        "virt-carryover-guard", "virt-carryover-ledger", "virt-carryover-monitor"]
    assert result["active_write_capable"] is False  # none of these names match a write-capable pattern


def test_detect_legacy_bandwidth_automation_finds_active_write_capable_job(tmp_path):
    (tmp_path / "virt-carryover-auto").write_text("0 * * * * root /root/virt-carryover-auto.py\n")
    result = installer.detect_legacy_bandwidth_automation(cron_dir=str(tmp_path))
    assert result["found_active"] == ["virt-carryover-auto"]
    assert result["active_write_capable"] is True


def test_detect_legacy_bandwidth_automation_disabled_job_is_not_active(tmp_path):
    """Matches the real, observed convention on ir1: a write-capable legacy job that was
    deliberately turned off by renaming its cron.d file with a .disabled suffix."""
    (tmp_path / "virt-carryover-auto.cron.disabled").write_text("0 * * * * root /root/virt-carryover-auto.py\n")
    result = installer.detect_legacy_bandwidth_automation(cron_dir=str(tmp_path))
    assert result["found_active"] == []
    assert result["found_disabled"] == ["virt-carryover-auto.cron.disabled"]
    assert result["active_write_capable"] is False


def test_enable_auto_renewal_refuses_when_legacy_write_capable_job_active(cli_env, monkeypatch, tmp_path):
    (tmp_path / "virt-bandwidth-topup").write_text("0 * * * * root /root/virt-bandwidth-topup.py\n")
    monkeypatch.setattr(installer, "LEGACY_CRON_DIR", str(tmp_path))
    renewal_cli.cmd_install(argparse_namespace())
    result = installer.enable_auto_renewal(cli_env["config_dir"], renewal_cli.SYSTEMD_OUT_DIR)
    assert result["ok"] is False
    assert any("foreign" in p for p in result["problems"])
    # Never touched the legacy file itself.
    assert (tmp_path / "virt-bandwidth-topup").read_text() == "0 * * * * root /root/virt-bandwidth-topup.py\n"
    # Never granted write capability despite the refusal.
    assert not os.path.exists(os.path.join(cli_env["config_dir"], "WRITE_APPROVED"))


def test_enable_auto_renewal_proceeds_with_explicit_override(cli_env, monkeypatch, tmp_path):
    (tmp_path / "virt-bandwidth-topup").write_text("0 * * * * root /root/virt-bandwidth-topup.py\n")
    monkeypatch.setattr(installer, "LEGACY_CRON_DIR", str(tmp_path))
    renewal_cli.cmd_install(argparse_namespace())
    result = installer.enable_auto_renewal(cli_env["config_dir"], renewal_cli.SYSTEMD_OUT_DIR,
                                             activate_timer=False,
                                             override_legacy_write_conflict=True)
    assert result["ok"] is True
    assert os.path.exists(os.path.join(cli_env["config_dir"], "WRITE_APPROVED"))
    assert any("proceeded despite" in s for s in result["steps"])


# ---------- health_check --------------------------------------------------------------------------

def test_health_check_ok_after_fresh_install(cli_env):
    renewal_cli.cmd_install(argparse_namespace())
    result = installer.health_check(cli_env["config_dir"], cli_env["state_dir"])
    assert result["ok"] is True
    assert result["problems"] == []


def test_health_check_detects_corrupt_policy_json(cli_env):
    renewal_cli.cmd_install(argparse_namespace())
    policy_path = os.path.join(cli_env["config_dir"], "policy.json")
    with open(policy_path, "w") as f:
        f.write("{not valid json")
    result = installer.health_check(cli_env["config_dir"], cli_env["state_dir"])
    assert result["ok"] is False
    assert any("policy.json" in p for p in result["problems"])


# ---------- renewal_cli.py install-* CLI commands -------------------------------------------------

def test_cmd_install_detect_reports_fresh(cli_env, capsys):
    rc = renewal_cli.cmd_install_detect(argparse_namespace())
    out = capsys.readouterr().out
    assert rc == 0
    assert '"existing": false' in out


def test_cmd_install_upgrade_succeeds_after_install(cli_env, capsys):
    renewal_cli.cmd_install(argparse_namespace())
    rc = renewal_cli.cmd_install_upgrade(argparse_namespace())
    out = capsys.readouterr().out
    assert rc == 0
    assert "Upgrade succeeded" in out


def test_cmd_install_repair_succeeds_after_install(cli_env, capsys):
    renewal_cli.cmd_install(argparse_namespace())
    rc = renewal_cli.cmd_install_repair(argparse_namespace())
    out = capsys.readouterr().out
    assert rc == 0
    assert "Repair succeeded" in out


def test_cmd_install_rollback_requires_yes_flag(cli_env, capsys):
    renewal_cli.cmd_install(argparse_namespace())
    rc = renewal_cli.cmd_install_rollback(argparse_namespace(backup_file="x.tar.gz", yes=False))
    out = capsys.readouterr().out
    assert rc == 1
    assert "OVERWRITE" in out


def test_cmd_install_rollback_restores_with_yes_flag(cli_env, capsys):
    renewal_cli.cmd_install(argparse_namespace())
    archive = installer.backup_before_change(cli_env["config_dir"], cli_env["state_dir"],
                                                cli_env["backup_dir"], label="good")
    rc = renewal_cli.cmd_install_rollback(
        argparse_namespace(backup_file=os.path.basename(archive), yes=True))
    out = capsys.readouterr().out
    assert rc == 0
    assert "Restored config" in out


def test_cmd_install_health_check_ok_after_install_and_activation(cli_env, capsys, monkeypatch):
    """v1.10.3: cmd_install_health_check now also checks real systemd state
    (check_systemd=True). A plain cmd_install() alone does NOT activate any real systemd
    unit (that's a separate, explicit step -- see test_service_activation.py), so this test
    simulates the state AFTER that activation step succeeded, via the same
    service_activation._systemctl mock point every other systemd-aware test in this project
    uses -- never touching the real host's systemd."""
    import service_activation as sa
    monkeypatch.setattr(sa, "_systemctl",
                         lambda *a, **k: {"ok": True, "stdout": "enabled" if a and a[0] == "is-enabled"
                                          else ("active" if a and a[0] == "is-active" else ""),
                                          "stderr": ""})
    renewal_cli.cmd_install(argparse_namespace())
    rc = renewal_cli.cmd_install_health_check(argparse_namespace())
    out = capsys.readouterr().out
    assert rc == 0
    assert '"ok": true' in out


def test_cmd_install_health_check_flags_unactivated_core_timers(cli_env, capsys, monkeypatch):
    """The exact regression this was added to prevent: a fresh install whose core timers
    were never actually installed/enabled into real systemd must be reported as UNHEALTHY,
    not silently 'ok' -- this is what would have surfaced the `ir2` problem immediately
    instead of requiring manual systemctl/journal investigation."""
    import service_activation as sa
    monkeypatch.setattr(sa, "_systemctl",
                         lambda *a, **k: {"ok": False, "stdout": "disabled" if a and a[0] == "is-enabled"
                                          else "inactive", "stderr": ""})
    renewal_cli.cmd_install(argparse_namespace())
    rc = renewal_cli.cmd_install_health_check(argparse_namespace())
    out = capsys.readouterr().out
    assert rc == 1
    assert '"ok": false' in out
    assert "is not enabled" in out


def test_cmd_install_health_check_flags_a_failed_service(cli_env, capsys, monkeypatch):
    import service_activation as sa

    def fake_systemctl(*args, **kwargs):
        if args and args[0] == "is-enabled":
            return {"ok": True, "stdout": "enabled", "stderr": ""}
        if args and args[0] == "is-active":
            return {"ok": True, "stdout": "active", "stderr": ""}
        if args and args[0] == "is-failed":
            return {"ok": False, "stdout": "failed", "stderr": ""}
        return {"ok": True, "stdout": "", "stderr": ""}

    monkeypatch.setattr(sa, "_systemctl", fake_systemctl)
    renewal_cli.cmd_install(argparse_namespace())
    rc = renewal_cli.cmd_install_health_check(argparse_namespace())
    out = capsys.readouterr().out
    assert rc == 1
    assert '"ok": false' in out
    assert "FAILED state" in out


def test_health_check_direct_call_defaults_to_no_systemd_check(cli_env):
    """installer.health_check()'s own default (check_systemd=False) must stay unaffected by
    whatever the real host's systemd state is -- this is the exact function updater.py's
    apply_update() uses as its own default post-update rollback gate, which must never fail
    an update just because this particular install never had its timers activated."""
    renewal_cli.cmd_install(argparse_namespace())
    result = installer.health_check(cli_env["config_dir"], cli_env["state_dir"])
    assert result["ok"] is True
    assert result["problems"] == []
    assert "systemd" not in result


# ---------- menu.action_install wizard (fresh/upgrade/repair dispatch) ---------------------------

def test_action_install_runs_fresh_install_when_none_detected(cli_env, monkeypatch, capsys):
    import menu
    monkeypatch.setattr(menu.renewal_cli, "CONFIG_DIR", cli_env["config_dir"])
    monkeypatch.setattr(menu.renewal_cli, "STATE_DIR", cli_env["state_dir"])
    monkeypatch.setattr(menu.renewal_cli, "BACKUP_DIR", cli_env["backup_dir"])
    style = menu.Style(enabled=False)
    menu.action_install(style)
    out = capsys.readouterr().out
    assert "running a fresh install" in out
    assert os.path.exists(os.path.join(cli_env["state_dir"], "test-node.sqlite3"))


def test_action_install_offers_upgrade_for_existing_install(cli_env, monkeypatch, capsys):
    import menu
    renewal_cli.cmd_install(argparse_namespace())
    monkeypatch.setattr(menu.renewal_cli, "CONFIG_DIR", cli_env["config_dir"])
    monkeypatch.setattr(menu.renewal_cli, "STATE_DIR", cli_env["state_dir"])
    monkeypatch.setattr(menu.renewal_cli, "BACKUP_DIR", cli_env["backup_dir"])
    monkeypatch.setattr("builtins.input", lambda *a: "u")
    style = menu.Style(enabled=False)
    menu.action_install(style)
    out = capsys.readouterr().out
    assert "Existing installation detected" in out
    assert "Upgrade succeeded" in out
    assert "Post-change health check: OK" in out


def test_action_install_offers_repair_for_existing_install(cli_env, monkeypatch, capsys):
    import menu
    renewal_cli.cmd_install(argparse_namespace())
    monkeypatch.setattr(menu.renewal_cli, "CONFIG_DIR", cli_env["config_dir"])
    monkeypatch.setattr(menu.renewal_cli, "STATE_DIR", cli_env["state_dir"])
    monkeypatch.setattr(menu.renewal_cli, "BACKUP_DIR", cli_env["backup_dir"])
    monkeypatch.setattr("builtins.input", lambda *a: "r")
    style = menu.Style(enabled=False)
    menu.action_install(style)
    out = capsys.readouterr().out
    assert "Repair succeeded" in out


def test_uninstall_optional_module_rejects_unknown_module(cli_env):
    with pytest.raises(ValueError):
        installer.uninstall_optional_module("nope", cli_env["config_dir"],
                                              renewal_cli.SYSTEMD_OUT_DIR)


def _mock_systemctl_for_uninstall(monkeypatch, tmp_path, pre_existing_unit: str = None):
    """Shared helper: uninstall_optional_module() now ALWAYS real-disables systemd state
    (v1.10.11, extended from backup_schedule-only in v1.10.10) -- every test below must
    redirect SYSTEMD_UNIT_DIR to a disposable path and mock _systemctl, never touching the
    real host's /etc/systemd/system, same convention as every other systemd-aware test in
    this project."""
    import service_activation as sa
    disposable = tmp_path / "fake-etc-systemd-system"
    disposable.mkdir(exist_ok=True)
    if pre_existing_unit:
        (disposable / pre_existing_unit).write_text("# fake unit\n")
    monkeypatch.setattr(sa, "SYSTEMD_UNIT_DIR", str(disposable))
    monkeypatch.setattr(sa, "_systemctl", lambda *a, **k: {"ok": True, "stdout": "", "stderr": ""})


@pytest.mark.parametrize("module_name,settings_module,settings_loader,unit_name", [
    ("telegram", "telegram_config", "load_telegram_settings", "virt-renewal-telegram-bot.service"),
    ("web", "web_config", "load_web_settings", "virt-renewal-web.service"),
    ("agent", "agent_config", "load_agent_settings", "virt-renewal-agent.service"),
])
def test_uninstall_optional_module_disables_and_removes_unit(cli_env, module_name,
                                                                settings_module, settings_loader,
                                                                unit_name, monkeypatch, tmp_path):
    renewal_cli.cmd_install(argparse_namespace())  # generates the systemd units
    assert os.path.exists(os.path.join(renewal_cli.SYSTEMD_OUT_DIR, unit_name))
    _mock_systemctl_for_uninstall(monkeypatch, tmp_path, pre_existing_unit=unit_name)

    import importlib
    mod = importlib.import_module(settings_module)
    # Enable it first so disabling is a real, observable state change.
    settings = getattr(mod, settings_loader)(cli_env["config_dir"])
    settings.enabled = True
    save_fn_name = settings_loader.replace("load_", "save_")
    getattr(mod, save_fn_name)(cli_env["config_dir"], settings)

    result = installer.uninstall_optional_module(module_name, cli_env["config_dir"],
                                                    renewal_cli.SYSTEMD_OUT_DIR)
    assert result["disabled"] is True
    assert result["secrets_purged"] is False
    assert unit_name in result["units_removed"]
    assert not os.path.exists(os.path.join(renewal_cli.SYSTEMD_OUT_DIR, unit_name))
    # v1.10.11: the REAL systemd service, not just the generated template, must be
    # genuinely stopped/disabled too.
    assert result["systemd_disabled"] is True

    reloaded = getattr(mod, settings_loader)(cli_env["config_dir"])
    assert reloaded.enabled is False


def test_uninstall_optional_module_keeps_secrets_by_default(cli_env, monkeypatch, tmp_path):
    _mock_systemctl_for_uninstall(monkeypatch, tmp_path)
    import telegram_config as tc
    secrets_path = tc.default_secrets_path(cli_env["config_dir"])
    tc.store_telegram_secrets(secrets_path, bot_token="123:ABC")
    installer.uninstall_optional_module("telegram", cli_env["config_dir"],
                                          renewal_cli.SYSTEMD_OUT_DIR)
    assert os.path.exists(secrets_path)


def test_uninstall_optional_module_purges_secrets_when_requested(cli_env, monkeypatch, tmp_path):
    _mock_systemctl_for_uninstall(monkeypatch, tmp_path)
    import telegram_config as tc
    secrets_path = tc.default_secrets_path(cli_env["config_dir"])
    tc.store_telegram_secrets(secrets_path, bot_token="123:ABC")
    result = installer.uninstall_optional_module("telegram", cli_env["config_dir"],
                                                    renewal_cli.SYSTEMD_OUT_DIR,
                                                    purge_secrets=True)
    assert result["secrets_purged"] is True
    assert not os.path.exists(secrets_path)


def test_uninstall_optional_module_never_touches_core_renewal_config(cli_env, monkeypatch, tmp_path):
    _mock_systemctl_for_uninstall(monkeypatch, tmp_path)
    renewal_cli.cmd_install(argparse_namespace())
    nodes_path = os.path.join(cli_env["config_dir"], "nodes.json")
    before = open(nodes_path).read()
    installer.uninstall_optional_module("telegram", cli_env["config_dir"],
                                          renewal_cli.SYSTEMD_OUT_DIR)
    after = open(nodes_path).read()
    assert before == after
    assert os.path.exists(os.path.join(cli_env["state_dir"], "test-node.sqlite3"))


def test_cmd_uninstall_module_cli(cli_env, capsys, monkeypatch, tmp_path):
    _mock_systemctl_for_uninstall(monkeypatch, tmp_path)
    renewal_cli.cmd_install(argparse_namespace())
    rc = renewal_cli.cmd_uninstall_module(
        argparse_namespace(module="telegram", purge_secrets=False))
    out = capsys.readouterr().out
    assert rc == 0
    assert "disabled" in out


def test_cmd_uninstall_module_cli_rejects_unknown_module(cli_env, capsys):
    rc = renewal_cli.cmd_uninstall_module(argparse_namespace(module="nope", purge_secrets=False))
    out = capsys.readouterr().out
    assert rc == 1
    assert "unknown module" in out


def test_uninstall_optional_module_backup_schedule_really_disables_real_systemd_timer(
        cli_env, monkeypatch, tmp_path):
    """backup_schedule is the one optional module menu.py's action_configure_backup_schedule
    can genuinely ACTIVATE in real systemd (v1.10.10 fix) -- disabling it here must be
    equally real, never leave a live timer running against disabled=True config. Mocks the
    same service_activation._systemctl chokepoint every other systemd-aware test in this
    project uses, and redirects SYSTEMD_UNIT_DIR to a disposable path -- never the real
    host's /etc/systemd/system."""
    renewal_cli.cmd_install(argparse_namespace())
    import service_activation as sa
    disposable_systemd_dir = tmp_path / "fake-etc-systemd-system"
    disposable_systemd_dir.mkdir()
    # disable_and_remove_units() only calls `systemctl disable` for a timer it finds
    # actually present in SYSTEMD_UNIT_DIR -- simulate the real prior-activation state
    # (see the enable-path test above) so this test genuinely exercises the disable call,
    # not a vacuous no-op over an already-empty directory.
    (disposable_systemd_dir / "virt-renewal-backup.service").write_text("# fake unit\n")
    (disposable_systemd_dir / "virt-renewal-backup.timer").write_text("# fake unit\n")
    monkeypatch.setattr(sa, "SYSTEMD_UNIT_DIR", str(disposable_systemd_dir))
    calls = []
    def fake_systemctl(*a, **k):
        calls.append(a)
        return {"ok": True, "stdout": "", "stderr": ""}
    monkeypatch.setattr(sa, "_systemctl", fake_systemctl)

    result = installer.uninstall_optional_module("backup_schedule", cli_env["config_dir"],
                                                    renewal_cli.SYSTEMD_OUT_DIR)
    assert result["systemd_disabled"] is True
    assert ("disable", "--now", "virt-renewal-backup.timer") in calls


def test_uninstall_optional_module_backup_schedule_reports_systemd_failure(
        cli_env, monkeypatch, tmp_path):
    import service_activation as sa
    disposable_systemd_dir = tmp_path / "fake-etc-systemd-system"
    disposable_systemd_dir.mkdir()
    (disposable_systemd_dir / "virt-renewal-backup.timer").write_text("# fake unit\n")
    monkeypatch.setattr(sa, "SYSTEMD_UNIT_DIR", str(disposable_systemd_dir))
    monkeypatch.setattr(sa, "_systemctl",
                         lambda *a, **k: {"ok": False, "stdout": "", "stderr": "denied"})
    result = installer.uninstall_optional_module("backup_schedule", cli_env["config_dir"],
                                                    renewal_cli.SYSTEMD_OUT_DIR)
    assert result["systemd_disabled"] is False
    assert result["systemd_problems"]


def test_action_install_cancel_does_nothing(cli_env, monkeypatch, capsys):
    import menu
    renewal_cli.cmd_install(argparse_namespace())
    monkeypatch.setattr(menu.renewal_cli, "CONFIG_DIR", cli_env["config_dir"])
    monkeypatch.setattr(menu.renewal_cli, "STATE_DIR", cli_env["state_dir"])
    monkeypatch.setattr(menu.renewal_cli, "BACKUP_DIR", cli_env["backup_dir"])
    monkeypatch.setattr("builtins.input", lambda *a: "b")
    style = menu.Style(enabled=False)
    menu.action_install(style)
    out = capsys.readouterr().out
    assert "Cancelled" in out


# ---------- v1.10.13: independent watchdog for the readiness notifier itself ----------

def _mock_watchdog_systemctl(monkeypatch, tmp_path, pre_existing_state=None):
    """pre_existing_state: None (no unit files at all -- simulates never-installed),
    'disabled' (files present, but is-enabled/is-active report disabled/inactive), or
    'healthy' (enabled/active)."""
    import service_activation as sa
    disposable = tmp_path / "fake-etc-systemd-system"
    disposable.mkdir(exist_ok=True)
    if pre_existing_state in ("disabled", "healthy"):
        (disposable / "virt-renewal-readiness-notifier.service").write_text("# fake\n")
        (disposable / "virt-renewal-readiness-notifier.timer").write_text("# fake\n")
    monkeypatch.setattr(sa, "SYSTEMD_UNIT_DIR", str(disposable))

    state = {"enabled": pre_existing_state == "healthy"}

    def fake_systemctl(*args, **kwargs):
        if args and args[0] == "is-enabled":
            return {"ok": state["enabled"], "stdout": "enabled" if state["enabled"] else "disabled", "stderr": ""}
        if args and args[0] == "is-active":
            return {"ok": state["enabled"], "stdout": "active" if state["enabled"] else "inactive", "stderr": ""}
        if args and args[0] == "is-failed":
            return {"ok": True, "stdout": "inactive", "stderr": ""}
        if args and args[0] == "enable":
            state["enabled"] = True
            return {"ok": True, "stdout": "", "stderr": ""}
        if args and args[0] == "daemon-reload":
            return {"ok": True, "stdout": "", "stderr": ""}
        return {"ok": True, "stdout": "", "stderr": ""}

    monkeypatch.setattr(sa, "_systemctl", fake_systemctl)
    return disposable


def test_watchdog_reenables_a_disabled_notifier_timer(monkeypatch, tmp_path):
    import service_activation as sa
    _mock_watchdog_systemctl(monkeypatch, tmp_path, pre_existing_state="disabled")
    systemd_out_dir = tmp_path / "systemd-out"
    systemd_out_dir.mkdir()
    (systemd_out_dir / "virt-renewal-readiness-notifier.service").write_text("# generated\n")
    (systemd_out_dir / "virt-renewal-readiness-notifier.timer").write_text("# generated\n")

    result = sa.watchdog_check_readiness_notifier(str(tmp_path / "config"), str(systemd_out_dir))
    assert result["action"] == "re-enabled"


def test_watchdog_noop_when_already_healthy(monkeypatch, tmp_path):
    import service_activation as sa
    _mock_watchdog_systemctl(monkeypatch, tmp_path, pre_existing_state="healthy")
    result = sa.watchdog_check_readiness_notifier(str(tmp_path / "config"), str(tmp_path / "systemd-out"))
    assert result["action"] == "none"
    assert result["reason"] == "already healthy"


def test_watchdog_respects_intentional_operator_disable_marker(monkeypatch, tmp_path):
    """CORE requirement: the watchdog must NEVER reverse a deliberate operator shutdown."""
    import service_activation as sa
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    (config_dir / "NOTIFIER_DISABLED_BY_OPERATOR").write_text("intentional\n")
    _mock_watchdog_systemctl(monkeypatch, tmp_path, pre_existing_state="disabled")
    called = []
    monkeypatch.setattr(sa, "install_and_enable_units", lambda *a, **k: called.append(1))

    result = sa.watchdog_check_readiness_notifier(str(config_dir), str(tmp_path / "systemd-out"))
    assert result["action"] == "none"
    assert "operator" in result["reason"]
    assert called == []  # never even attempted


def test_cmd_dry_run_without_flag_never_touches_systemd(cli_env, monkeypatch, tmp_path):
    """Default behavior (no --check-notifier-watchdog): a plain `dry-run` must never touch
    systemd at all -- this is what used to leak real systemd writes during an ordinary
    test run before this flag existed."""
    import service_activation as sa
    # cli_env's fake node defaults to mode="ssh" -- mock the fetch so this test doesn't
    # waste 30s on a real, doomed connection attempt to a TEST-NET-3 address, same
    # convention every other fast dry-run test in this project already uses.
    monkeypatch.setattr(renewal_cli.sm, "fetch_live_rows", lambda ssh_cmd=None: [])
    called = []
    monkeypatch.setattr(sa, "watchdog_check_readiness_notifier", lambda *a, **k: called.append(1))
    renewal_cli.cmd_install(argparse_namespace())
    renewal_cli.cmd_dry_run(argparse_namespace())
    assert called == []


def test_cmd_dry_run_with_flag_runs_the_watchdog(cli_env, monkeypatch, tmp_path):
    import service_activation as sa
    monkeypatch.setattr(renewal_cli.sm, "fetch_live_rows", lambda ssh_cmd=None: [])
    called = []
    monkeypatch.setattr(sa, "watchdog_check_readiness_notifier",
                         lambda *a, **k: (called.append(1), {"action": "none", "reason": "already healthy"})[1])
    renewal_cli.cmd_install(argparse_namespace())
    renewal_cli.cmd_dry_run(argparse_namespace(check_notifier_watchdog=True))
    assert called == [1]


def test_cmd_disable_readiness_notifier_creates_marker_and_cmd_enable_removes_it(
        cli_env, monkeypatch, tmp_path):
    import service_activation as sa
    _mock_watchdog_systemctl(monkeypatch, tmp_path, pre_existing_state="healthy")
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    renewal_cli.cmd_install(argparse_namespace())

    rc = renewal_cli.cmd_disable_readiness_notifier(argparse_namespace())
    assert rc == 0
    marker = sa.notifier_disabled_by_operator_marker_path(renewal_cli.CONFIG_DIR)
    assert os.path.exists(marker)

    rc2 = renewal_cli.cmd_enable_readiness_notifier(argparse_namespace())
    assert rc2 == 0
    assert not os.path.exists(marker)


# ---------- v1.11.0 P0: health_check surfaces monitor staleness as a real problem ----------

def test_health_check_flags_stale_monitor_data_as_a_problem(cli_env):
    """Real production incident: doctor/readiness reported fully healthy for ~42 hours while
    the monitor had silently stopped polling. health_check must now treat genuinely stale
    monitor data as a problem (result['ok'] = False), not something only a raw timestamp
    column could reveal to someone doing their own math."""
    import shadow_monitor as sm
    from datetime import datetime, timedelta, timezone
    renewal_cli.cmd_install(argparse_namespace())
    node = renewal_cli.nodes_mod.load_nodes(renewal_cli._node_config_path())[0]
    conn = sm.open_db(node.db_path(cli_env["state_dir"]))
    stale_time = (datetime.now(timezone.utc) - timedelta(hours=42)).isoformat()
    conn.execute("INSERT INTO monitor_checkpoints (id, last_poll_at, last_poll_row_count, "
                 "first_poll_at) VALUES (1, ?, 5, ?)", (stale_time, stale_time))
    conn.commit()
    conn.close()

    result = installer.health_check(cli_env["config_dir"], cli_env["state_dir"])
    assert result["ok"] is False
    assert any("STALE" in p for p in result["problems"])
    assert result["monitor_freshness"][node.node_id]["status"] == "STALE"


def test_health_check_missing_monitor_data_is_not_a_problem_for_a_fresh_install(cli_env):
    """A brand-new install that has never polled yet is not unhealthy, just not started --
    same convention health_check already uses for 'no backups exist yet'."""
    renewal_cli.cmd_install(argparse_namespace())
    result = installer.health_check(cli_env["config_dir"], cli_env["state_dir"])
    node = renewal_cli.nodes_mod.load_nodes(renewal_cli._node_config_path())[0]
    assert result["monitor_freshness"][node.node_id]["status"] == "MISSING"
    assert result["ok"] is True


# ---------- v1.11.0 P0: lock-conflict detection (SuccessExitStatus=75 hides from is-failed) ----

def test_health_check_flags_persistent_lock_conflict_on_the_monitor_service(cli_env, monkeypatch):
    """A lock-timeout (exit 75) does NOT fail the unit (SuccessExitStatus=75 on the real
    template), so the ordinary is-failed check can never see it -- this is exactly the gap
    that let the real 42-hour incident hide. check_recent_lock_conflicts must catch it via
    the unit's own last-exit-code property instead."""
    import service_activation as sa

    def fake_systemctl(*args, **kwargs):
        if args and args[0] == "is-enabled":
            return {"ok": True, "stdout": "enabled", "stderr": ""}
        if args and args[0] == "is-active":
            return {"ok": True, "stdout": "active", "stderr": ""}
        if args and args[0] == "is-failed":
            return {"ok": True, "stdout": "inactive", "stderr": ""}  # NOT failed -- the gap
        if args and args[0] == "show" and "virt-renewal-monitor.service" in args:
            return {"ok": True, "stdout": "75", "stderr": ""}
        if args and args[0] == "show":
            return {"ok": True, "stdout": "0", "stderr": ""}
        return {"ok": True, "stdout": "", "stderr": ""}

    monkeypatch.setattr(sa, "_systemctl", fake_systemctl)
    renewal_cli.cmd_install(argparse_namespace())
    result = installer.health_check(cli_env["config_dir"], cli_env["state_dir"], check_systemd=True)
    assert result["ok"] is False
    assert any("could not acquire the shared renewal lock" in p for p in result["problems"])
    assert result["lock_conflicts"]["virt-renewal-monitor.service"]["lock_conflict"] is True
    assert result["lock_conflicts"]["virt-renewal-apply.service"]["lock_conflict"] is False


def test_health_check_normal_zero_exit_is_never_flagged_as_a_lock_conflict(cli_env, monkeypatch):
    import service_activation as sa

    def fake_systemctl(*args, **kwargs):
        if args and args[0] == "is-enabled":
            return {"ok": True, "stdout": "enabled", "stderr": ""}
        if args and args[0] == "is-active":
            return {"ok": True, "stdout": "active", "stderr": ""}
        if args and args[0] == "is-failed":
            return {"ok": True, "stdout": "inactive", "stderr": ""}
        if args and args[0] == "show":
            return {"ok": True, "stdout": "0", "stderr": ""}
        return {"ok": True, "stdout": "", "stderr": ""}

    monkeypatch.setattr(sa, "_systemctl", fake_systemctl)
    renewal_cli.cmd_install(argparse_namespace())
    result = installer.health_check(cli_env["config_dir"], cli_env["state_dir"], check_systemd=True)
    assert result["ok"] is True
    assert not any("could not acquire the shared renewal lock" in p for p in result["problems"])


# ---------- v1.11.0-rc.2 P0: install-rollback (full archive) had NO replay-risk protection ----
# Real gap found during acceptance review: backup.restore_db() (single-DB path, used by
# `rollback`/cmd_rollback) refuses by default to resurrect an already-APPLIED renewal, but
# installer.rollback() (full ARCHIVE path, used by `install-rollback`/cmd_install_rollback)
# copied every database straight over live state with NO equivalent check at all.

def test_install_rollback_refuses_to_resurrect_an_already_applied_renewal_for_replay(cli_env):
    renewal_cli.cmd_install(argparse_namespace())
    import shadow_monitor as sm
    db_path = os.path.join(cli_env["state_dir"], "self.sqlite3")
    sm.open_db(db_path).close()  # create schema (operations table etc.)

    # A full backup taken BEFORE any renewal was ever applied.
    archive = backup_mod.create_full_backup_archive(cli_env["state_dir"], cli_env["config_dir"],
                                                       cli_env["backup_dir"], label="pre-application")

    # Now a renewal genuinely gets APPLIED (exactly like the real IR1 incident's outcome).
    import writer as writer_mod
    conn = sqlite3.connect(db_path)
    writer_mod.record_operation_start(conn, "op1", "self", 62, "62|123|1", Decimal("1065"))
    writer_mod.record_operation_result(conn, "op1", "APPLIED", api_response="ok",
                                         verified_after_quota_gb=Decimal("1065"))
    conn.close()

    # Restoring the pre-application archive must be BLOCKED by default.
    with pytest.raises(backup_mod.ReplayRiskError):
        installer.rollback(archive, cli_env["config_dir"], cli_env["state_dir"])

    # The live database must be UNTOUCHED -- the APPLIED record must still be there.
    conn = sqlite3.connect(db_path)
    op = conn.execute("SELECT status FROM operations WHERE vpsid=62").fetchone()
    conn.close()
    assert op == ("APPLIED",), "the restore must not have proceeded -- the record must survive"

    # With the explicit override, it's the operator's deliberate choice.
    result = installer.rollback(archive, cli_env["config_dir"], cli_env["state_dir"],
                                 allow_replay_risk=True)
    assert result["restored_databases"]


def test_cmd_install_rollback_refuses_replay_risk_without_the_override_flag(cli_env, capsys):
    renewal_cli.cmd_install(argparse_namespace())
    import shadow_monitor as sm
    db_path = os.path.join(cli_env["state_dir"], "self.sqlite3")
    sm.open_db(db_path).close()  # create schema (operations table etc.)
    archive_path = backup_mod.create_full_backup_archive(
        cli_env["state_dir"], cli_env["config_dir"], cli_env["backup_dir"], label="pre-application")
    archive_name = os.path.basename(archive_path)

    import writer as writer_mod
    conn = sqlite3.connect(db_path)
    writer_mod.record_operation_start(conn, "op1", "self", 63, "63|123|1", Decimal("3321"))
    writer_mod.record_operation_result(conn, "op1", "APPLIED", api_response="ok",
                                         verified_after_quota_gb=Decimal("3321"))
    conn.close()

    rc = renewal_cli.cmd_install_rollback(
        argparse_namespace(backup_file=archive_name, yes=True, allow_replay_risk=False))
    assert rc == 1
    assert "replay" in capsys.readouterr().out.lower()
    conn = sqlite3.connect(db_path)
    op = conn.execute("SELECT status FROM operations WHERE vpsid=63").fetchone()
    conn.close()
    assert op == ("APPLIED",)

    rc2 = renewal_cli.cmd_install_rollback(
        argparse_namespace(backup_file=archive_name, yes=True, allow_replay_risk=True))
    assert rc2 == 0


def test_install_rollback_unaffected_when_no_replay_risk_exists(cli_env):
    """A completely ordinary rollback (no APPLIED operations at risk) must behave exactly as
    before -- this fix must never block a safe, routine restore."""
    renewal_cli.cmd_install(argparse_namespace())
    archive = backup_mod.create_full_backup_archive(cli_env["state_dir"], cli_env["config_dir"],
                                                       cli_env["backup_dir"], label="routine")
    result = installer.rollback(archive, cli_env["config_dir"], cli_env["state_dir"])
    assert result["restored_databases"] or result["restored_config"]


# ---------- v1.11.0-rc.2: automated systemd upgrade reconciliation -------------------------
# Real operator friction this closes: every release that changes a systemd unit template
# (e.g. the fixed-scheduling/bounded-lock fix earlier in v1.11.0) previously required an
# administrator to manually `cp` the regenerated files into /etc/systemd/system and restart
# them by hand. install-upgrade must now do this automatically for anything ALREADY
# activated, while never activating something new, never re-enabling something an
# administrator deliberately disabled, and never touching a drop-in override.

def _write_fake_unit(path, content="# fake unit\n"):
    path.write_text(content)


def test_resync_refreshes_and_restarts_an_already_enabled_timer(monkeypatch, tmp_path):
    import service_activation as sa
    src_dir = tmp_path / "src"
    src_dir.mkdir()
    dest_dir = tmp_path / "fake-etc-systemd-system"
    dest_dir.mkdir()
    _write_fake_unit(src_dir / "virt-renewal-monitor.service", "# NEW content\n")
    _write_fake_unit(src_dir / "virt-renewal-monitor.timer", "# NEW content\n")
    _write_fake_unit(dest_dir / "virt-renewal-monitor.service", "# OLD content\n")
    _write_fake_unit(dest_dir / "virt-renewal-monitor.timer", "# OLD content\n")
    monkeypatch.setattr(sa, "SYSTEMD_UNIT_DIR", str(dest_dir))

    calls = []
    def fake_systemctl(*a, **k):
        calls.append(a)
        if a[0] == "is-enabled":
            return {"ok": True, "stdout": "enabled", "stderr": ""}
        return {"ok": True, "stdout": "", "stderr": ""}
    monkeypatch.setattr(sa, "_systemctl", fake_systemctl)

    result = sa.resync_activated_units(str(src_dir), [("virt-renewal-monitor.service",
                                                          "virt-renewal-monitor.timer")])
    assert result["ok"] is True
    assert "virt-renewal-monitor.timer" in result["refreshed"]
    assert "virt-renewal-monitor.timer" in result["restarted"]
    assert (dest_dir / "virt-renewal-monitor.timer").read_text() == "# NEW content\n"
    assert ("restart", "virt-renewal-monitor.timer") in calls
    assert ("daemon-reload",) in calls


def test_resync_never_activates_a_unit_that_was_never_previously_installed(monkeypatch, tmp_path):
    """The core safety guarantee: a unit that was NEVER installed (operator never activated
    it) must be left completely untouched -- this is never a new-activation mechanism."""
    import service_activation as sa
    src_dir = tmp_path / "src"
    src_dir.mkdir()
    dest_dir = tmp_path / "fake-etc-systemd-system"
    dest_dir.mkdir()  # empty -- nothing was ever activated
    _write_fake_unit(src_dir / "virt-renewal-monitor.service")
    _write_fake_unit(src_dir / "virt-renewal-monitor.timer")
    monkeypatch.setattr(sa, "SYSTEMD_UNIT_DIR", str(dest_dir))

    calls = []
    monkeypatch.setattr(sa, "_systemctl", lambda *a, **k: calls.append(a) or
                         {"ok": True, "stdout": "", "stderr": ""})

    result = sa.resync_activated_units(str(src_dir), [("virt-renewal-monitor.service",
                                                          "virt-renewal-monitor.timer")])
    assert result["skipped_not_previously_activated"] == ["virt-renewal-monitor.timer"]
    assert result["refreshed"] == []
    assert result["restarted"] == []
    assert calls == []  # NOT EVEN daemon-reload -- zero systemctl calls for a no-op resync
    assert not os.path.exists(dest_dir / "virt-renewal-monitor.service")


def test_resync_never_re_enables_a_timer_an_administrator_deliberately_disabled(monkeypatch, tmp_path):
    """Preserve intentional administrator state: a timer that is currently DISABLED (the
    administrator's deliberate choice, or it stayed disabled since a fresh install) must
    have its content refreshed (so it's correct whenever re-enabled) but must NEVER be
    restarted/enabled by an upgrade."""
    import service_activation as sa
    src_dir = tmp_path / "src"
    src_dir.mkdir()
    dest_dir = tmp_path / "fake-etc-systemd-system"
    dest_dir.mkdir()
    _write_fake_unit(src_dir / "virt-renewal-hostnet-sync.service", "# NEW\n")
    _write_fake_unit(src_dir / "virt-renewal-hostnet-sync.timer", "# NEW\n")
    _write_fake_unit(dest_dir / "virt-renewal-hostnet-sync.service", "# OLD\n")
    _write_fake_unit(dest_dir / "virt-renewal-hostnet-sync.timer", "# OLD\n")
    monkeypatch.setattr(sa, "SYSTEMD_UNIT_DIR", str(dest_dir))

    calls = []
    def fake_systemctl(*a, **k):
        calls.append(a)
        if a[0] == "is-enabled":
            return {"ok": False, "stdout": "disabled", "stderr": ""}
        return {"ok": True, "stdout": "", "stderr": ""}
    monkeypatch.setattr(sa, "_systemctl", fake_systemctl)

    result = sa.resync_activated_units(str(src_dir), [("virt-renewal-hostnet-sync.service",
                                                          "virt-renewal-hostnet-sync.timer")])
    assert result["skipped_intentionally_disabled"] == ["virt-renewal-hostnet-sync.timer"]
    assert "virt-renewal-hostnet-sync.timer" in result["refreshed"]  # content still refreshed
    assert result["restarted"] == []  # but never restarted/enabled
    assert (dest_dir / "virt-renewal-hostnet-sync.timer").read_text() == "# NEW\n"
    assert ("restart", "virt-renewal-hostnet-sync.timer") not in calls
    assert ("enable", "--now", "virt-renewal-hostnet-sync.timer") not in calls


def test_resync_never_touches_an_administrator_drop_in_override(monkeypatch, tmp_path):
    import service_activation as sa
    src_dir = tmp_path / "src"
    src_dir.mkdir()
    dest_dir = tmp_path / "fake-etc-systemd-system"
    dest_dir.mkdir()
    _write_fake_unit(src_dir / "virt-renewal-monitor.service")
    _write_fake_unit(src_dir / "virt-renewal-monitor.timer")
    _write_fake_unit(dest_dir / "virt-renewal-monitor.service")
    _write_fake_unit(dest_dir / "virt-renewal-monitor.timer")
    drop_in_dir = dest_dir / "virt-renewal-monitor.timer.d"
    drop_in_dir.mkdir()
    override_file = drop_in_dir / "override.conf"
    override_file.write_text("[Timer]\nRandomizedDelaySec=30\n")  # administrator's own customization
    monkeypatch.setattr(sa, "SYSTEMD_UNIT_DIR", str(dest_dir))
    monkeypatch.setattr(sa, "_systemctl",
                         lambda *a, **k: {"ok": True, "stdout": "enabled" if a[0] == "is-enabled" else "",
                                          "stderr": ""})

    result = sa.resync_activated_units(str(src_dir), [("virt-renewal-monitor.service",
                                                          "virt-renewal-monitor.timer")])
    assert "virt-renewal-monitor.timer.d" in result["drop_ins_preserved"]
    assert override_file.read_text() == "[Timer]\nRandomizedDelaySec=30\n"  # completely untouched


def test_resync_is_atomic_never_leaves_a_tmp_file_behind(monkeypatch, tmp_path):
    import service_activation as sa
    src_dir = tmp_path / "src"
    src_dir.mkdir()
    dest_dir = tmp_path / "fake-etc-systemd-system"
    dest_dir.mkdir()
    _write_fake_unit(src_dir / "virt-renewal-apply.service")
    _write_fake_unit(src_dir / "virt-renewal-apply.timer")
    _write_fake_unit(dest_dir / "virt-renewal-apply.service")
    _write_fake_unit(dest_dir / "virt-renewal-apply.timer")
    monkeypatch.setattr(sa, "SYSTEMD_UNIT_DIR", str(dest_dir))
    monkeypatch.setattr(sa, "_systemctl",
                         lambda *a, **k: {"ok": True, "stdout": "enabled" if a[0] == "is-enabled" else "",
                                          "stderr": ""})
    sa.resync_activated_units(str(src_dir), [sa.WRITE_CAPABLE_UNIT])
    assert not any(f.endswith(".tmp") for f in os.listdir(dest_dir))


def test_resync_write_capable_unit_never_restarts_if_never_previously_enabled(monkeypatch, tmp_path):
    """The write-capable apply timer must never be a NEW capability granted by an upgrade --
    confirmed here via the same general mechanism (never-previously-installed -> skip)."""
    import service_activation as sa
    src_dir = tmp_path / "src"
    src_dir.mkdir()
    dest_dir = tmp_path / "fake-etc-systemd-system"
    dest_dir.mkdir()  # apply.timer was never installed -- auto-renewal never authorized
    _write_fake_unit(src_dir / "virt-renewal-apply.service")
    _write_fake_unit(src_dir / "virt-renewal-apply.timer")
    monkeypatch.setattr(sa, "SYSTEMD_UNIT_DIR", str(dest_dir))
    calls = []
    monkeypatch.setattr(sa, "_systemctl", lambda *a, **k: calls.append(a) or
                         {"ok": True, "stdout": "", "stderr": ""})

    result = sa.resync_activated_units(str(src_dir), [sa.WRITE_CAPABLE_UNIT])
    assert result["skipped_not_previously_activated"] == ["virt-renewal-apply.timer"]
    assert calls == []


def test_resync_one_unit_failure_never_blocks_other_units(monkeypatch, tmp_path):
    import service_activation as sa
    src_dir = tmp_path / "src"
    src_dir.mkdir()
    dest_dir = tmp_path / "fake-etc-systemd-system"
    dest_dir.mkdir()
    # Monitor: source file missing (simulates a generation problem) -- must be reported,
    # never crash the whole resync.
    _write_fake_unit(dest_dir / "virt-renewal-monitor.service")
    _write_fake_unit(dest_dir / "virt-renewal-monitor.timer")
    # Apply: fully present on both sides -- must still succeed independently.
    _write_fake_unit(src_dir / "virt-renewal-apply.service")
    _write_fake_unit(src_dir / "virt-renewal-apply.timer")
    _write_fake_unit(dest_dir / "virt-renewal-apply.service")
    _write_fake_unit(dest_dir / "virt-renewal-apply.timer")
    monkeypatch.setattr(sa, "SYSTEMD_UNIT_DIR", str(dest_dir))
    monkeypatch.setattr(sa, "_systemctl",
                         lambda *a, **k: {"ok": True, "stdout": "enabled" if a[0] == "is-enabled" else "",
                                          "stderr": ""})

    result = sa.resync_activated_units(
        str(src_dir),
        [("virt-renewal-monitor.service", "virt-renewal-monitor.timer"), sa.WRITE_CAPABLE_UNIT])
    assert result["ok"] is False
    assert any("missing generated unit file" in p for p in result["problems"])
    assert "virt-renewal-apply.timer" in result["restarted"]  # the OTHER unit still succeeded


def test_resync_reports_a_daemon_reload_failure(monkeypatch, tmp_path):
    import service_activation as sa
    src_dir = tmp_path / "src"
    src_dir.mkdir()
    dest_dir = tmp_path / "fake-etc-systemd-system"
    dest_dir.mkdir()
    _write_fake_unit(src_dir / "virt-renewal-monitor.service")
    _write_fake_unit(src_dir / "virt-renewal-monitor.timer")
    _write_fake_unit(dest_dir / "virt-renewal-monitor.service")
    _write_fake_unit(dest_dir / "virt-renewal-monitor.timer")
    monkeypatch.setattr(sa, "SYSTEMD_UNIT_DIR", str(dest_dir))
    monkeypatch.setattr(sa, "_systemctl",
                         lambda *a, **k: {"ok": False, "stdout": "", "stderr": "dbus unavailable"}
                         if a[0] == "daemon-reload" else {"ok": True, "stdout": "enabled", "stderr": ""})

    result = sa.resync_activated_units(str(src_dir), [("virt-renewal-monitor.service",
                                                          "virt-renewal-monitor.timer")])
    assert result["ok"] is False
    assert any("daemon-reload" in p for p in result["problems"])
    assert result["restarted"] == []  # never attempted a restart after a failed reload


# ---------- install-upgrade end-to-end: automated resync wired in, no manual copy needed ----

def test_install_upgrade_automatically_resyncs_an_already_activated_core_timer(cli_env, monkeypatch):
    """End-to-end proof that `install-upgrade` no longer requires a manual systemd copy
    step for an install that was already activated -- this is the exact real operator
    friction the user asked to be eliminated."""
    renewal_cli.cmd_install(argparse_namespace())
    import service_activation as sa
    disposable = str(cli_env["state_dir"]) + "-fake-etc-systemd-system"
    os.makedirs(disposable)
    _write_fake_unit(Path(disposable) / "virt-renewal-monitor.service", "# OLD\n")
    _write_fake_unit(Path(disposable) / "virt-renewal-monitor.timer", "# OLD\n")
    monkeypatch.setattr(sa, "SYSTEMD_UNIT_DIR", disposable)
    monkeypatch.setattr(sa, "_systemctl",
                         lambda *a, **k: {"ok": True, "stdout": "enabled" if a[0] == "is-enabled" else "",
                                          "stderr": ""})

    rc = renewal_cli.cmd_install_upgrade(argparse_namespace())
    assert rc == 0
    new_content = (Path(disposable) / "virt-renewal-monitor.timer").read_text()
    assert "OnCalendar=*-*-* *:0/5:00" in new_content  # the NEW fixed-schedule template


def test_install_upgrade_resync_is_a_safe_noop_with_no_prior_activation(cli_env):
    """Default test environment: nothing was ever activated in real systemd (SYSTEMD_UNIT_DIR
    points at the real host's /etc/systemd/system, which has nothing named virt-renewal-*
    -- confirmed separately via manual host inspection). install-upgrade must not fail or
    hang because of this."""
    rc = renewal_cli.cmd_install_upgrade(argparse_namespace())
    assert rc == 0


# ---------- v1.11.0 stable: idempotent reconciliation of KNOWN obsolete drop-ins -----------
# Real situation found during IR1/IR2 pre-deployment audit: both nodes carry manually-applied
# stopgap .d/ drop-ins (bounded lock wait, fixed OnCalendar) from before this release existed.
# Left in place, they would silently shadow the new base unit's improvements (-E 75,
# --check-notifier-watchdog) forever. This must positively identify and remove ONLY the exact
# known-obsolete shapes, and conservatively preserve anything else (including genuine
# administrator customizations) -- verified here using the REAL content captured from IR1/IR2.

REAL_IR1_MONITOR_LOCKWAIT = (
    "[Service]\nExecStart=\nExecStart=/usr/bin/flock -w 120 /run/tixo-renewal.lock "
    "/usr/bin/python3 /opt/tixo-renewal/bin/renewal_cli.py dry-run\n")
REAL_IR1_APPLY_LOCKWAIT = (
    "[Service]\nExecStart=\nExecStart=/usr/bin/flock -w 120 /run/tixo-renewal.lock "
    "/usr/bin/python3 /opt/tixo-renewal/bin/renewal_cli.py apply-due --node self "
    "--non-interactive\n")
REAL_IR1_MONITOR_SCHEDULE = (
    "[Timer]\nOnBootSec=\nOnUnitActiveSec=\nOnCalendar=\nOnCalendar=*-*-* *:0/5:00\n"
    "AccuracySec=1s\nRandomizedDelaySec=0\n")
REAL_IR2_PYTHONPATH = '[Service]\nEnvironment="PYTHONPATH=/opt/tixo-renewal/lib"\n'

NEW_MONITOR_SERVICE_CONTENT = (
    "[Service]\nExecStart=/usr/bin/flock -w 120 -E 75 /run/tixo-renewal.lock "
    "/usr/bin/python3 /opt/tixo-renewal/bin/renewal_cli.py dry-run --check-notifier-watchdog\n")
NEW_APPLY_SERVICE_CONTENT = (
    "[Service]\nExecStart=/usr/bin/flock -w 120 -E 75 /run/tixo-renewal.lock "
    "/usr/bin/python3 /opt/tixo-renewal/bin/renewal_cli.py apply-due --node self "
    "--non-interactive\n")
NEW_MONITOR_TIMER_CONTENT = (
    "[Timer]\nOnCalendar=*-*-* *:0/5:00\nAccuracySec=1s\nRandomizedDelaySec=0\n")


def test_reconcile_removes_the_real_ir1_monitor_lockwait_dropin(tmp_path, monkeypatch):
    import service_activation as sa
    dest_dir = tmp_path / "fake-etc-systemd-system"
    dropin_dir = dest_dir / "virt-renewal-monitor.service.d"
    dropin_dir.mkdir(parents=True)
    (dropin_dir / "lock-wait.conf").write_text(REAL_IR1_MONITOR_LOCKWAIT)
    src_dir = tmp_path / "src"
    src_dir.mkdir()
    (src_dir / "virt-renewal-monitor.service").write_text(NEW_MONITOR_SERVICE_CONTENT)
    monkeypatch.setattr(sa, "SYSTEMD_UNIT_DIR", str(dest_dir))
    monkeypatch.setattr(sa, "_systemctl", lambda *a, **k: {"ok": True, "stdout": "", "stderr": ""})

    result = sa.reconcile_known_obsolete_dropins(
        str(src_dir), [("virt-renewal-monitor.service", "virt-renewal-monitor.timer")])
    assert result["removed"] == ["virt-renewal-monitor.service.d/lock-wait.conf"]
    assert not (dropin_dir / "lock-wait.conf").exists()
    assert not dropin_dir.exists()  # now-empty override dir is also tidied up


def test_reconcile_removes_the_real_ir1_apply_lockwait_and_schedule_dropins(tmp_path, monkeypatch):
    import service_activation as sa
    dest_dir = tmp_path / "fake-etc-systemd-system"
    (dest_dir / "virt-renewal-apply.service.d").mkdir(parents=True)
    (dest_dir / "virt-renewal-apply.service.d" / "lock-wait.conf").write_text(REAL_IR1_APPLY_LOCKWAIT)
    (dest_dir / "virt-renewal-monitor.timer.d").mkdir(parents=True)
    (dest_dir / "virt-renewal-monitor.timer.d" / "schedule.conf").write_text(REAL_IR1_MONITOR_SCHEDULE)
    src_dir = tmp_path / "src"
    src_dir.mkdir()
    (src_dir / "virt-renewal-apply.service").write_text(NEW_APPLY_SERVICE_CONTENT)
    (src_dir / "virt-renewal-monitor.timer").write_text(NEW_MONITOR_TIMER_CONTENT)
    monkeypatch.setattr(sa, "SYSTEMD_UNIT_DIR", str(dest_dir))
    monkeypatch.setattr(sa, "_systemctl", lambda *a, **k: {"ok": True, "stdout": "", "stderr": ""})

    result = sa.reconcile_known_obsolete_dropins(
        str(src_dir),
        [("virt-renewal-monitor.service", "virt-renewal-monitor.timer"), sa.WRITE_CAPABLE_UNIT])
    assert "virt-renewal-apply.service.d/lock-wait.conf" in result["removed"]
    assert "virt-renewal-monitor.timer.d/schedule.conf" in result["removed"]


def test_reconcile_preserves_the_real_ir2_pythonpath_customization(tmp_path, monkeypatch):
    """The exact real case: IR2's monitor.service.d/ contains BOTH the obsolete lock-wait.conf
    AND an unrelated pythonpath.conf administrator customization in the SAME directory --
    only the former may ever be removed."""
    import service_activation as sa
    dest_dir = tmp_path / "fake-etc-systemd-system"
    dropin_dir = dest_dir / "virt-renewal-monitor.service.d"
    dropin_dir.mkdir(parents=True)
    (dropin_dir / "lock-wait.conf").write_text(REAL_IR1_MONITOR_LOCKWAIT)
    (dropin_dir / "pythonpath.conf").write_text(REAL_IR2_PYTHONPATH)
    src_dir = tmp_path / "src"
    src_dir.mkdir()
    (src_dir / "virt-renewal-monitor.service").write_text(NEW_MONITOR_SERVICE_CONTENT)
    monkeypatch.setattr(sa, "SYSTEMD_UNIT_DIR", str(dest_dir))
    monkeypatch.setattr(sa, "_systemctl", lambda *a, **k: {"ok": True, "stdout": "", "stderr": ""})

    result = sa.reconcile_known_obsolete_dropins(
        str(src_dir), [("virt-renewal-monitor.service", "virt-renewal-monitor.timer")])
    assert result["removed"] == ["virt-renewal-monitor.service.d/lock-wait.conf"]
    assert result["preserved"] == ["virt-renewal-monitor.service.d/pythonpath.conf"]
    assert (dropin_dir / "pythonpath.conf").exists()
    assert (dropin_dir / "pythonpath.conf").read_text() == REAL_IR2_PYTHONPATH
    assert dropin_dir.exists()  # NOT removed -- a real file still remains inside


def test_reconcile_preserves_a_genuine_customization_with_a_different_timeout_value(tmp_path, monkeypatch):
    """Falsifiable: a drop-in that LOOKS similar but uses a different, genuinely customized
    wait value (90s instead of the one real value, 120s, that was ever manually applied) must
    never be auto-removed -- this proves the matcher isn't overly broad."""
    import service_activation as sa
    dest_dir = tmp_path / "fake-etc-systemd-system"
    dropin_dir = dest_dir / "virt-renewal-monitor.service.d"
    dropin_dir.mkdir(parents=True)
    custom = ("[Service]\nExecStart=\nExecStart=/usr/bin/flock -w 90 /run/tixo-renewal.lock "
              "/usr/bin/python3 /opt/tixo-renewal/bin/renewal_cli.py dry-run\n")
    (dropin_dir / "lock-wait.conf").write_text(custom)
    src_dir = tmp_path / "src"
    src_dir.mkdir()
    (src_dir / "virt-renewal-monitor.service").write_text(NEW_MONITOR_SERVICE_CONTENT)
    monkeypatch.setattr(sa, "SYSTEMD_UNIT_DIR", str(dest_dir))
    monkeypatch.setattr(sa, "_systemctl", lambda *a, **k: {"ok": True, "stdout": "", "stderr": ""})

    result = sa.reconcile_known_obsolete_dropins(
        str(src_dir), [("virt-renewal-monitor.service", "virt-renewal-monitor.timer")])
    assert result["removed"] == []
    assert result["preserved"] == ["virt-renewal-monitor.service.d/lock-wait.conf"]
    assert custom == (dropin_dir / "lock-wait.conf").read_text()


def test_reconcile_preserves_a_schedule_dropin_with_a_different_offset(tmp_path, monkeypatch):
    import service_activation as sa
    dest_dir = tmp_path / "fake-etc-systemd-system"
    dropin_dir = dest_dir / "virt-renewal-monitor.timer.d"
    dropin_dir.mkdir(parents=True)
    custom = ("[Timer]\nOnCalendar=\nOnCalendar=*-*-* *:1/5:00\nAccuracySec=1s\n"
              "RandomizedDelaySec=0\n")
    (dropin_dir / "schedule.conf").write_text(custom)
    src_dir = tmp_path / "src"
    src_dir.mkdir()
    (src_dir / "virt-renewal-monitor.timer").write_text(NEW_MONITOR_TIMER_CONTENT)
    monkeypatch.setattr(sa, "SYSTEMD_UNIT_DIR", str(dest_dir))
    monkeypatch.setattr(sa, "_systemctl", lambda *a, **k: {"ok": True, "stdout": "", "stderr": ""})

    result = sa.reconcile_known_obsolete_dropins(
        str(src_dir), [("virt-renewal-monitor.service", "virt-renewal-monitor.timer")])
    assert result["removed"] == []
    assert result["preserved"] == ["virt-renewal-monitor.timer.d/schedule.conf"]


def test_reconcile_is_idempotent_second_run_finds_nothing_left(tmp_path, monkeypatch):
    import service_activation as sa
    dest_dir = tmp_path / "fake-etc-systemd-system"
    dropin_dir = dest_dir / "virt-renewal-monitor.service.d"
    dropin_dir.mkdir(parents=True)
    (dropin_dir / "lock-wait.conf").write_text(REAL_IR1_MONITOR_LOCKWAIT)
    src_dir = tmp_path / "src"
    src_dir.mkdir()
    (src_dir / "virt-renewal-monitor.service").write_text(NEW_MONITOR_SERVICE_CONTENT)
    monkeypatch.setattr(sa, "SYSTEMD_UNIT_DIR", str(dest_dir))
    monkeypatch.setattr(sa, "_systemctl", lambda *a, **k: {"ok": True, "stdout": "", "stderr": ""})

    pairs = [("virt-renewal-monitor.service", "virt-renewal-monitor.timer")]
    first = sa.reconcile_known_obsolete_dropins(str(src_dir), pairs)
    second = sa.reconcile_known_obsolete_dropins(str(src_dir), pairs)
    assert first["removed"] == ["virt-renewal-monitor.service.d/lock-wait.conf"]
    assert second["removed"] == []
    assert second["preserved"] == []
    assert second["ok"] is True


def test_reconcile_safe_noop_when_no_dropin_directory_exists(tmp_path, monkeypatch):
    import service_activation as sa
    dest_dir = tmp_path / "fake-etc-systemd-system"
    dest_dir.mkdir()
    src_dir = tmp_path / "src"
    src_dir.mkdir()
    monkeypatch.setattr(sa, "SYSTEMD_UNIT_DIR", str(dest_dir))
    calls = []
    monkeypatch.setattr(sa, "_systemctl", lambda *a, **k: calls.append(a) or
                         {"ok": True, "stdout": "", "stderr": ""})
    result = sa.reconcile_known_obsolete_dropins(
        str(src_dir), [("virt-renewal-monitor.service", "virt-renewal-monitor.timer")])
    assert result == {"ok": True, "removed": [], "preserved": [], "problems": []}
    assert calls == []  # no daemon-reload when nothing was removed


def test_install_upgrade_wires_in_dropin_reconciliation_end_to_end(cli_env, monkeypatch):
    """End-to-end: install-upgrade, with an already-activated monitor timer carrying the
    real obsolete drop-in, both resyncs the base unit AND removes the now-redundant
    drop-in -- exactly the real IR1/IR2 pre-deployment situation."""
    renewal_cli.cmd_install(argparse_namespace())
    import service_activation as sa
    disposable = str(Path(cli_env["state_dir"]).parent / "fake-etc-systemd-system")
    os.makedirs(disposable)
    _write_fake_unit(Path(disposable) / "virt-renewal-monitor.service", "# OLD\n")
    _write_fake_unit(Path(disposable) / "virt-renewal-monitor.timer", "# OLD\n")
    dropin_dir = Path(disposable) / "virt-renewal-monitor.service.d"
    dropin_dir.mkdir()
    (dropin_dir / "lock-wait.conf").write_text(REAL_IR1_MONITOR_LOCKWAIT)
    monkeypatch.setattr(sa, "SYSTEMD_UNIT_DIR", disposable)
    monkeypatch.setattr(sa, "_systemctl",
                         lambda *a, **k: {"ok": True, "stdout": "enabled" if a[0] == "is-enabled" else "",
                                          "stderr": ""})

    rc = renewal_cli.cmd_install_upgrade(argparse_namespace())
    assert rc == 0
    assert not (dropin_dir / "lock-wait.conf").exists()
    new_service_content = (Path(disposable) / "virt-renewal-monitor.service").read_text()
    assert "-E 75" in new_service_content
    assert "--check-notifier-watchdog" in new_service_content
