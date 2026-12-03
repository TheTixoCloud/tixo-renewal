# TixoCloud Control Center v1.11.0-rc.2 — Automated Systemd Reconciliation + Rollback Safety Fix

Supersedes v1.11.0-rc.1 (tag and artifact preserved, not overwritten). Addresses the
explicit gaps identified in rc.1's acceptance review: the upgrade procedure still required
manual systemd unit copying, and a real financial-safety gap was found in the full-archive
rollback path.

## 1. Automated systemd upgrade reconciliation (closes rc.1's main gap)

**The upgrade procedure no longer requires manually copying systemd service or timer
files.** `install-upgrade` now automatically reconciles any unit that is **already
activated** in real systemd via `service_activation.resync_activated_units()`:

- Refreshes the on-disk unit content and restarts it, if (and only if) it was previously
  installed AND currently enabled.
- Refreshes the content but **never re-enables** a timer an administrator deliberately
  disabled (content is correct whenever they do re-enable it; an upgrade reconciles
  content, never authorization).
- **Never activates a unit for the first time** — a genuinely new activation decision
  remains an explicit, separate operator action, unchanged from this project's established
  principle since v1.10.3.
- **Never touches a `<unit>.d/` administrator drop-in override directory.**
- Every unit file is written atomically (temp file + `os.replace`) so a crash mid-upgrade
  can never leave a corrupt unit in place; one unit's failure never blocks any other.

Proven by 10 dedicated tests (refresh+restart, never-activates-new, never-re-enables-
disabled, drop-in preservation, atomicity, partial-failure isolation, daemon-reload-failure
handling, end-to-end `install-upgrade` wiring) plus a real packaged-artifact round
confirming `doctor` correctly reports "not previously activated, still requires an explicit
first activation" for a never-activated install and performs zero systemctl calls in that
case (verified: no pollution of the real host's systemd).

**Testing scope note:** this is tested via in-process monkeypatching of
`service_activation.SYSTEMD_UNIT_DIR` — the same methodology this module has used since its
original v1.10.3 introduction, and explicitly documented in its own module docstring
("never touch the real /etc/systemd/system from automated tests"). A real end-to-end test
against an isolated systemd instance (container/VM) was not performed in this sandbox,
which has no isolated systemd available and where touching the real shared host's systemd
is correctly out of scope.

## 2. P0 financial-safety fix: install-rollback had no replay-risk protection

Real gap found during acceptance review, not a reported incident. `backup.restore_db()`
(the single-database path used by `rollback`/`cmd_rollback`) has refused since v1.10.13 to
resurrect an already-APPLIED renewal by default. `installer.rollback()` (the **full-archive**
path used by `install-rollback`/`cmd_install_rollback`) had no equivalent check — it copied
every bundled database straight over live state unconditionally.

Fixed with identical semantics: refuses by default (`backup.ReplayRiskError`), proceeds only
with explicit `--allow-replay-risk` after independent confirmation. Verified against the
real packaged artifact: a pre-application archive is correctly blocked (live state
untouched, VPS 62 remains `APPLIED`), while a routine post-application archive restores
normally.

## 3. TUI live-execution testing gap closed

Previously disclosed limitation since v1.10.13 (the multi-node fix in `tui_textual.py` was
syntax-verified only). `textual` was installed in an isolated venv and the running App was
genuinely exercised via Textual's own headless Pilot test harness: starts, composes its
layout, survives real keyboard input, and correctly resolves `node_id="self"` from the
actual configured node at runtime. New tests skip cleanly (not fail) wherever `textual`
isn't installed.

## Regression

Full suite: **1511 passed, 1 skipped** (the new TUI Pilot test, which requires `textual` —
not installed in the main test environment; it genuinely passed in the isolated venv where
it was installed, see above). 0 failed.

## Release artifacts

- Package: `deploy/tixo-renewal-package.tar.gz`
- **SHA-256**: `f79c8e083b07b2101e824833eb31c2cd70f51d6296ab2d374d2b02aa966c62f6` (reproducible,
  confirmed twice; deliberately different from rc.1's checksum)
- Tag: `v1.11.0-rc.2`
- rc.1's tag (`v1.11.0-rc.1`) and artifact are preserved, untouched.

## Automated deployment procedure (when approved)

Per node: download + verify checksum → `scp` → re-verify on node → `backup-full --label
pre-v1.11.0-upgrade` → extract, `cp -f lib/*.py bin/*.py` over existing → `install-upgrade`.
**That is the complete procedure** — `install-upgrade` itself now handles systemd
reconciliation automatically for every unit IR1/IR2 already have activated. No further
manual systemd steps are required.

## Rollback procedure

`install-rollback --backup-file <pre-upgrade-archive> --yes`. If this would resurrect an
already-APPLIED renewal, it is now correctly BLOCKED by default — re-run with
`--allow-replay-risk` only after independently confirming the restored operations state is
safe. Then re-run `install-upgrade` to regenerate matching-version unit templates (which
will also auto-resync them).
