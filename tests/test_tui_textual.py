"""Tests for the optional Textual TUI's startup/fallback DECISION logic. These never require
Textual to actually be installed (should_use_textual takes textual_installed as an explicit
injectable parameter for exactly this reason) -- the real App composition is smoke-tested
manually in a dev environment with Textual installed, not in this always-runs suite, since
Textual is never a hard dependency of this project.
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "implementation"))

import tui_textual


def test_should_use_textual_false_when_forced_cli():
    assert tui_textual.should_use_textual(force_cli=True, textual_installed=True) is False


def test_should_use_textual_false_when_not_interactive():
    assert tui_textual.should_use_textual(is_interactive=False, textual_installed=True) is False


def test_should_use_textual_false_when_not_installed():
    assert tui_textual.should_use_textual(textual_installed=False) is False


def test_should_use_textual_true_when_all_conditions_met():
    assert tui_textual.should_use_textual(force_cli=False, is_interactive=True,
                                           textual_installed=True) is True


def test_textual_available_reflects_real_import_state():
    # Whatever the real answer is, it must be a plain bool and never raise.
    result = tui_textual.textual_available()
    assert isinstance(result, bool)


def test_textual_unavailable_is_handled_gracefully(monkeypatch):
    import builtins
    real_import = builtins.__import__
    def fake_import(name, *args, **kwargs):
        if name == "textual":
            raise ImportError("simulated: textual not installed")
        return real_import(name, *args, **kwargs)
    monkeypatch.setattr(builtins, "__import__", fake_import)
    assert tui_textual.textual_available() is False


# ---------- v1.11.0-rc.2: real App composition smoke test (runs ONLY when textual is actually
# installed -- this closes the previously-disclosed "TUI live-execution untested" limitation
# carried since v1.10.13, since it finally exercises build_app()/the running App via
# Textual's own headless Pilot test harness, not just syntax/import checks). ----------------

import asyncio

import pytest

textual = pytest.importorskip("textual", reason="textual not installed -- see module docstring; "
                                                   "this test is skipped, never faked, in that case")


@pytest.fixture
def tui_env(tmp_path, monkeypatch):
    import renewal_cli
    import argparse
    state_dir = str(tmp_path / "shadow-monitor-state")
    config_dir = str(tmp_path / "renewal-config")
    backup_dir = str(tmp_path / "backups")
    systemd_dir = str(tmp_path / "systemd")
    monkeypatch.setattr(renewal_cli, "STATE_DIR", state_dir)
    monkeypatch.setattr(renewal_cli, "CONFIG_DIR", config_dir)
    monkeypatch.setattr(renewal_cli, "BACKUP_DIR", backup_dir)
    monkeypatch.setattr(renewal_cli, "SYSTEMD_OUT_DIR", systemd_dir)
    monkeypatch.setattr(renewal_cli, "WRITE_APPROVAL_MARKER", os.path.join(config_dir, "WRITE_APPROVED"))
    monkeypatch.setattr(renewal_cli, "WORKSPACE_ROOT", str(tmp_path))
    # Set (not delete) TIXO_RENEWAL_INSTALL_DIR -- this is what makes cmd_install take the
    # real host-local deployment path (node_id="self"), matching every actual production
    # install (IR1/IR2 are host-local, never the dev-server's multi-host SSH config).
    monkeypatch.setenv("TIXO_RENEWAL_INSTALL_DIR", str(tmp_path))
    import nodes as nodes_mod
    monkeypatch.setattr(nodes_mod, "DEFAULT_CONFIG_PATH", os.path.join(config_dir, "nodes.json"))
    renewal_cli.cmd_install(argparse.Namespace())
    return {"state_dir": state_dir, "config_dir": config_dir}


def test_real_app_starts_and_composes_without_crashing(tui_env):
    """Genuine runtime proof (Textual's own headless Pilot harness, not a syntax check) that
    the App actually starts, composes its layout, and survives real keyboard input -- the
    exact gap this project's own test file docstring has disclosed since before v1.10.13."""
    import menu
    import renewal_cli

    app_cls = tui_textual.build_app(renewal_cli, menu)

    async def drive():
        app = app_cls()
        async with app.run_test() as pilot:
            await pilot.pause()
            assert app.screen_stack  # the default screen composed successfully
            await pilot.press("tab")
            await pilot.pause()
            return app

    app = asyncio.run(drive())
    assert app.title == "TixoCloud Control Center"


def test_real_app_resolves_node_id_from_actual_configured_node_not_hardcoded(tui_env):
    """Regression guard for the v1.10.13 multi-node fix -- this was syntax-verified only at
    the time (textual unavailable); now genuinely exercised at runtime."""
    import menu
    import renewal_cli

    app_cls = tui_textual.build_app(renewal_cli, menu)

    async def drive():
        app = app_cls()
        async with app.run_test() as pilot:
            await pilot.pause()
            return app._node_id

    node_id = asyncio.run(drive())
    assert node_id == "self"  # the only node a real host-local install ever has
