# TixoCloud Control Center v1.11.0 — Stable

**Status: officially released.** Both IR1 and IR2 independently passed real production
renewal acceptance prior to publication (see below). No code changed between the final
release candidate and this stable tag — only this document.

Validated functional source commit: `5ecf8a5`. Release-preparation HEAD: `ab87906` (adds
only this document; zero functional difference from `5ecf8a5`). Package SHA-256
`ba1ba4987bf1301950436097e353647e05c43dfa0d30f294b028f7cadee0a284` (reproducible, confirmed
across multiple independent rebuilds — identical to the validated `v1.11.0-rc.3` artifact).
Deployed identically to both IR1 and IR2, running continuously throughout the entire
acceptance window with zero further changes.

## Changelog (v1.10.13 → v1.11.0)

### P0 fixes, each tied to a real production incident
1. **Lock contention** — `flock -n` (fail-immediately) replaced with bounded wait
   `flock -w 120 -E 75`, with a dedicated, non-failing exit code for genuine contention.
   Real incident: ~42h monitor outage on IR1.
2. **Permanent fixed scheduling** — all six timers moved from relative
   (`OnBootSec`/`OnUnitActiveSec`, prone to drifting back into lockstep) to fixed
   `OnCalendar` (Monitor `:0`, Apply `:2`, Hostnet `:4` on a 5-min cadence; Inventory `:1`;
   Notifier `:6`; Backup daily `:07`), `AccuracySec=1s`, `RandomizedDelaySec=0`.
3. **Stale-monitor write protection** — `shadow_monitor.compute_monitor_freshness()`;
   `apply-due` now refuses to compute a NEW live-baseline proposal from stale/invalid
   monitor data (the durable backlog from v1.10.12 is explicitly unaffected and still
   honored). Real incident: readiness reported healthy for ~42h while polling had silently
   stopped.
4. **Low-usage reset detection** — the reset-shape heuristic now checks post-reset usage
   against an absolute near-zero floor instead of requiring a ≥10GB absolute drop, which
   unfairly rejected legitimate resets on small-quota VPS. Real incident: VPS 65 (86GB
   quota, 8.95GB pre-reset usage).
5. **Backup permission security** — directories 0700, files 0600, enforced explicitly in
   code (never relying on umask alone); idempotent remediation of pre-existing insecure
   backups via `doctor`. Real incident: scheduled archives created 644/world-readable.
6. **Rollback replay-risk gap** (found during this release's own acceptance review, not a
   reported incident) — `install-rollback` (full-archive restore) had no protection against
   resurrecting an already-APPLIED renewal, unlike the single-database `rollback` path since
   v1.10.13. Fixed with identical refuse-by-default / `--allow-replay-risk` semantics.
7. **Invalid backup timer `OnCalendar` expression** (found via real `systemd-analyze verify`
   during this release's own packaged-artifact testing) — a 24h interval's naively-stepped
   hour value (`00/24`) is rejected outright by systemd; fixed to use the plain daily form
   for any 24h-multiple interval.

### Automated systemd lifecycle (closes the "requires manual copying" gap)
8. **Automated systemd upgrade reconciliation** — `install-upgrade` now automatically
   refreshes and restarts any ALREADY-activated unit, never activates a new one, never
   re-enables a deliberately-disabled timer, never touches a `.d/` drop-in, writes
   atomically. No manual `cp .../systemd/*` step remains for an already-running install.
9. **Idempotent, conservative obsolete-drop-in reconciliation** — real situation found
   during IR1/IR2 pre-deployment audit: both nodes carried manually-applied stopgap `.d/`
   overrides (from before this release existed) that would have silently shadowed fixes #1
   and #2 above. `reconcile_known_obsolete_dropins()` positively identifies and removes
   ONLY the exact known-obsolete byte-for-byte patterns; anything else (a different value,
   a different offset, or a genuine customization like a `PYTHONPATH` override) is left
   completely untouched and reported for manual review. Verified against the real content
   captured from both IR1 and IR2 — including IR2's `pythonpath.conf`, confirmed preserved
   in production.

### New capability
10. **Lightweight CPU thermal-throttling reporting** — `hostinfo.get_thermal_throttle_info()`,
    deduplicated by physical package (never summed across replicated per-thread sysfs
    counters), distinguishes a historical (flat) throttle count from one currently
    increasing. Read-only; never touches governors/fans/BIOS/kernel parameters.
11. Watchdog: lock-conflict detection via each unit's own `ExecMainStatus` (catches exit-75
    contention that `SuccessExitStatus` deliberately hides from `is-failed`).
12. Bounded alert-log rotation (10MB cap) — performance-audit finding, not a reported
    incident.

## Test results (final, this candidate)

**1519 passed, 1 skipped, 0 failed.** The 1 skip is the real Textual-Pilot TUI runtime test,
skipped only because `textual` isn't installed in the main test environment — it was
installed in an isolated venv and genuinely passed 8/8 there, closing a limitation disclosed
since v1.10.13 (previously syntax-verified only).

## Security audit

No `shell=True`/`eval`/`exec`/`pickle`/`os.system` anywhere. All Virtualizor API calls use
`urllib.request.urlopen` with Python's default (verifying) TLS context. Credentials
redacted from error output, stored 0600. One real finding this cycle (backup permissions,
#5 above) — fixed and verified against production.

## Performance audit

DB indexes present on every hot query path. One real finding (unbounded alert log) — fixed
with rotation.

## Installation / upgrade / rollback — verified without undocumented manual intervention

- **Fresh install**: generates unit templates; first activation remains an explicit,
  deliberate operator action (unchanged principle since v1.10.3) — this is a design
  decision, not an oversight.
- **Upgrade of an already-activated install**: fully automated — code swap +
  `install-upgrade` alone resyncs systemd units, reconciles obsolete drop-ins, and restarts
  affected timers. Verified end-to-end on both IR1 and IR2 in production.
- **Rollback**: `install-rollback`/`rollback`, both with replay-risk protection by default.
- **Reinstall after uninstall**: verified (earlier acceptance round) to preserve
  credentials/config/policy across a real packaged-artifact uninstall→reinstall cycle.

## Complete acceptance matrix

| Requirement | Status |
|---|---|
| Lock contention / bounded wait | ✅ Fixed, tested (real `flock` subprocess + production) |
| Fixed staggered scheduling, all 6 timers | ✅ Fixed, tested (`systemd-analyze verify` + production `systemctl cat`) |
| Stale-monitor write protection | ✅ Fixed, tested |
| Low-usage reset detection | ✅ Fixed, tested (14 fixtures + real VPS 65/87 production renewals) |
| Backup permission security | ✅ Fixed, tested (production: IR1 26→26 files, IR2 18→18 files corrected) |
| Automated systemd upgrade (no manual copy) | ✅ Implemented, tested, verified in production on both nodes |
| Obsolete drop-in reconciliation | ✅ Implemented, tested against real IR1/IR2 content, verified in production |
| Rollback replay protection (both paths) | ✅ Fixed, tested |
| Watchdog lock-conflict detection | ✅ Implemented, tested |
| Thermal throttling reporting | ✅ Implemented, tested, cross-validated against real IR1/IR2 sysfs data |
| Historical missed-renewal reconciliation | ✅ Pre-existing (v1.10.12), reconfirmed on both nodes (no missed resets found) |
| Concurrent traffic purchase protection | ✅ Pre-existing, reconfirmed (17 engine tests) |
| VPS identity lifecycle | ✅ Pre-existing, reconfirmed |
| IR1 real production renewal acceptance | ✅ **PASSED** — 7 genuine renewals verified: VPS 87, 91, 92, 93, 94, 95, 129, 130 (8 total), all exact formula matches, all exactly-once |
| IR2 real production renewal acceptance | ✅ **PASSED** — VPS 25 (2026-12-10), exact formula match (793GB), exactly-once, real API evidence |

### Complete list of genuine verified production renewals since deployment

| Node | VPS | Old quota/usage | Expected | Applied | Date (UTC) |
|---|---|---:|---:|---:|---|
| IR1 | 87 | 536 / 215.46 | 421 | 421 | 2026-12-04 |
| IR1 | 91 | 6759 / 4926.33 | 1933 | 1933 | 2026-12-05 |
| IR1 | 92 | 707 / 558.33 | 249 | 249 | 2026-12-05 |
| IR1 | 93 | 24665 / 21930.26 | 2835 | 2835 | 2026-12-06 |
| IR1 | 94 | 12085 / 11073.22 | 1112 | 1112 | 2026-12-06 |
| IR1 | 95 | 8987 / 6496.45 | 2591 | 2591 | 2026-12-07 |
| IR1 | 129 | 24643 / 19579.77 | 5164 | 5164 | 2026-12-10 |
| IR1 | 130 | 4188 / 4177.53 | 111 | 111 | 2026-12-12 |
| IR2 | 25 | 1100 / 407.14 | 793 | 793 | 2026-12-10 |

Every row: exact `ceil(max(0,old_quota−old_used)+100)` match, `retry_count=0`, exactly one
`APPLIED` operation per VPS/period, zero duplicates, zero replays, independently
cross-referenced against the legacy monitor's own counter history on both nodes.

## Known limitations

- Bond/multi-uplink hostnet aggregation not implemented (matches both nodes' real
  single-interface configuration; bonds deliberately excluded from auto-suggestion).
- Fresh-install systemd activation remains a deliberate manual step by design, not
  automated — only an already-activated install's upgrades are automated.
- IR1/IR2 run sustained high CPU package temperatures. As of final acceptance, IR2's
  thermal-throttling counter has begun actively increasing (19→78 events observed over the
  acceptance window) and IR1's swap usage has risen to ~90%. Both are disclosed,
  ongoing **physical-infrastructure conditions, unrelated to this software release** —
  tracked separately from this release (see the project's infrastructure follow-up notes),
  never a reason to delay or revert this software.
- **Future maintenance item (no code change in this release)**: `menu._version_tuple()`
  does not robustly parse a version string containing a `-rc`-style suffix (e.g.
  `"1.11.0-rc.3"` parses to `(1,11,0,3)`, which would compare as "newer" than plain
  `"1.11.0"`). This has no effect on this release — no `-rc` tag was ever published as a
  GitHub Release, and the stable tag is the plain `v1.11.0` — but should be hardened
  (e.g. via `packaging.version` or a proper SemVer/prerelease-aware comparator) before any
  future release process that might publish a tagged pre-release as a formal GitHub Release.

## Rollback (if ever needed)

`install-rollback --backup-file <pre-upgrade-archive> --yes` (blocked by default if it
would replay a completed renewal; `--allow-replay-risk` only after independent confirmation
— never used in this deployment).

## Publication

Published as the official stable release, following independent, real production renewal
acceptance on both IR1 and IR2.
