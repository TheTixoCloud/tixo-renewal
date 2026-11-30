# TixoCloud Control Center v1.11.0-rc.1 — Production Stabilization

`renewal_cli.VERSION = "1.11.0"`. Comprehensive production stabilization release following
several real operational issues manually mitigated directly on IR1/IR2. Every validated
mitigation is now incorporated into source, installer, upgrade path, and service templates.

## 1. Lock contention (P0 — real incident: ~42h monitor outage, IR1)

`flock -n` (non-blocking: skip immediately on contention) replaced with a bounded wait:
`flock -w 120 -E 75`. A run that loses the race now waits up to 120s instead of silently
skipping; if the lock is still held after that, flock exits with a dedicated code (75,
`LOCK_CONFLICT_EXIT_CODE`) that is declared via `SuccessExitStatus` so systemd never
confuses a recoverable contention with a real crash. `TimeoutStartSec` raised accordingly on
both lock-holding units.

## 2. Permanent fixed scheduling (P0, same incident)

All six timers converted from relative scheduling (`OnBootSec`/`OnUnitActiveSec`, which can
gradually drift back into lockstep) to fixed `OnCalendar` scheduling with `AccuracySec=1s`,
`RandomizedDelaySec=0` — Monitor `:0`, Apply `:2`, Hostnet `:4` on the default 5-minute
cadence (the validated baseline already applied on both production nodes), Inventory `:1`,
Notifier `:6`, Backup daily at `:07`.

A real bug was caught during packaged-artifact acceptance testing (not just unit tests):
`OnCalendar=*-*-* 00/24:07:00` (the naive 24h-stepped form) is rejected outright by systemd
— a stepped hour value is only valid within 0-23. Fixed to use the plain daily form for any
24h-multiple interval; a real `systemd-analyze verify` regression test now runs against
every generated unit.

## 3. Stale-monitor protection (P0 — same incident class)

Readiness/`doctor` could report fully healthy for ~42 hours while the monitor had silently
stopped polling — nothing checked how old the last successful poll actually was.
`shadow_monitor.compute_monitor_freshness()` closes this: FRESH/STALE/MISSING/INVALID,
configurable threshold (default 30min). `doctor`/`status` report it explicitly; `apply-due`
skips computing a NEW live-baseline renewal proposal while stale (never acts on old
evidence), while the durable backlog (v1.10.12) — already-detected evidence captured while
fresh — is explicitly unaffected and keeps being honored. Resumes automatically once a fresh
poll lands; never needs manual re-arming.

## 4. Low-usage reset detection (P0 financial — real incident: VPS 65)

A legitimate monthly reset (old quota 86GB, pre-reset usage 8.95GB) was silently rejected as
"not reset-like" because the old heuristic required an absolute 10GB usage drop before
considering anything a reset — unfairly penalizing small-quota VPS whose entire allowance
never reaches 10GB. Fixed to check post-reset usage against an absolute near-zero floor
(matching Virtualizor's actual reset-to-~0 behavior) instead of the size of the drop. All 14
real production fixtures (VPS 62/63/64/65/68/69/70/71/72/119/121, IR2-11/13/14) verified
against the exact formula pipeline.

## 5. Backup permission security (P0 — real incident: 644 world-readable archives)

Backup directories are now explicitly `chmod 0700` and backup files `0600` in code
(`backup_db`, `create_full_backup_archive`, `restore_db`'s safety copies,
`encrypt_backup_file`) — never relying on umask alone, since `backup`/`backup-full` run
interactively too, outside any systemd context. `UMask=0077` added to the backup service as
defense in depth. New `harden_existing_backups()` remediation runs idempotently from
`doctor`, fixing any backup left over from a pre-v1.11.0 install. `doctor` now distinguishes
database-only snapshots from full archives.

## 6. Watchdog: lock-conflict detection

A lock-contention timeout (exit 75) does not fail the unit by design, so the ordinary
`is-failed` check can never see it. `service_activation.check_recent_lock_conflicts()`
reads each lock-sharing unit's own last-exit-code property instead, wired into
`installer.health_check` (only when the relevant timer is enabled) so `doctor` and the
readiness notifier's existing dedup/push machinery surface it automatically.

## 7. Lightweight hardware/thermal monitoring (new)

Real observations: IR1 packages at 73C/76C (one with historical throttling), IR2 at
93C/90C (throttling detected). `hostinfo.get_thermal_throttle_info()` reads each PHYSICAL
package's cumulative throttle count exactly once (dedup by physical package id — the sysfs
counter is replicated across every logical thread sharing a package, so summing across
`cpuN` entries would massively over-count), and with a persisted state file distinguishes a
historical (cumulative, flat) count from one that increased since the last check.
Read-only throughout; never touches governors, fans, BIOS, or kernel parameters.

## 8. Performance: bounded alert log

`readiness-alerts.log` was appended to forever. Normally slow-growing (dedup means only
genuinely new alerts are written) but not actually bounded — one size-based rotation (10MB
cap) keeps it bounded without losing recent history.

## Security audit (no changes needed)

- No `shell=True`, `eval`, `exec`, `pickle`, or `os.system` anywhere in the codebase.
- All Virtualizor API calls use `urllib.request.urlopen` with Python's default (verifying)
  TLS context — no certificate/hostname verification bypass found anywhere.
- Credentials/secrets already redacted from error messages (`writer.py`) and stored at 0600
  (`credentials.py`) prior to this release; both reconfirmed still correct.
- DB indexes already present on every hot query path (operations, snapshots, audit events,
  hostnet samples, inventory events, rate-limiting, web sessions).

## Already implemented and verified (prior releases, reconfirmed this cycle)

- Missed-renewal recovery/reconciliation (durable checkpoints, `reconcile-stale-renewals`,
  crash-recovery across interrupted API calls) — v1.10.12, extensive existing test coverage.
- VPS identity lifecycle (reused-ID detection, identity conflicts, inventory freshness) —
  `inventory.py`/`shadow_monitor.py`, 42 existing tests.
- Backup/restore replay-risk protection, VPS creation-date inventory, independent
  notifier watchdog — v1.10.13.

## Known limitation (not addressed this cycle — flagged, not fabricated)

Host network monitoring (section 10) monitors exactly one administrator-selected physical
interface per node, matching both real production nodes (IR1 `ens1f1`, IR2 `eno50`). Bond/
multi-uplink AGGREGATION across several physical interfaces simultaneously is not
implemented — bonds are deliberately excluded from auto-suggestion to avoid ambiguity, but
can still be manually configured as a single monitored interface. This is an existing,
disclosed scope boundary, not a regression.

## Regression

Full suite: 1504 passed. Reproducible build confirmed via two independent builds producing
an identical SHA-256: `812a99866f415425a6a0ff7e12e4f4739a98a4e90763eb137d2dbb4c0bf93f73`.

## Upgrade guide

Standard offline procedure (unchanged from v1.10.13): download + verify checksum → scp to
node → re-verify on node → `backup-full` (explicit) → extract new package, copy
`lib/*.py`+`bin/*.py` over the existing install → `install-upgrade`.

**New in this release:** `install-upgrade` regenerates the systemd unit *templates* under
`install_dir/systemd/` (now with the fixed OnCalendar schedule and bounded lock flags), but
does **not** automatically re-copy them into `/etc/systemd/system/` for an existing,
already-activated install — that has always been a separate, explicit step in this project
(`install-health-check`'s self-heal only re-copies a timer that is currently unhealthy).
**To actually apply the new fixed scheduling and bounded-lock flags to an already-running
production timer**, an operator must explicitly re-copy the regenerated unit files and
`daemon-reload`:
```
sudo cp <install_dir>/systemd/virt-renewal-{monitor,apply,hostnet-sync}.{service,timer} \
        <install_dir>/systemd/virt-renewal-{inventory-sync,readiness-notifier,backup}.{service,timer} \
        /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl restart virt-renewal-monitor.timer virt-renewal-apply.timer \
        virt-renewal-hostnet-sync.timer virt-renewal-inventory-sync.timer \
        virt-renewal-readiness-notifier.timer virt-renewal-backup.timer
```
This is an explicit, reviewable, state-changing production action — intentionally not
automated, consistent with every other systemd activation step in this project.

## Rollback guide

`install-rollback --backup-file <pre-upgrade-archive> --yes` restores config/state from the
explicit pre-upgrade backup taken by `install-upgrade` itself. If the new systemd units were
also manually re-copied per the upgrade guide above, re-copy the OLD unit files from that
same backup archive's `config/` extraction (or simply re-run `install-upgrade` after
rolling back the code, which regenerates templates matching the restored version) and
`daemon-reload` again.

## Configuration migration

None required. `monitor-health-settings.json` (new, optional) defaults to a 30-minute
staleness threshold if absent — no action needed unless a different threshold is wanted.

## Production readiness checklist

- [x] All P0 production incidents (lock contention, scheduling drift, stale-monitor
      silence, low-usage financial miscalculation, backup permissions) fixed with real,
      falsifiable regression tests.
- [x] Full regression suite green (1504 passed).
- [x] Reproducible build confirmed.
- [x] Real packaged-artifact testing (not just unit tests) for every new systemd template
      and the freshness guard, catching one real bug (invalid OnCalendar expression) along
      the way.
- [ ] Production deployment to IR1/IR2 — **NOT performed as part of this release engineering
      pass.** Per explicit production-safety instruction, any production deployment or
      state-changing operation requires separate explicit approval. This is a materially
      larger change than v1.10.13 (new lock semantics, new scheduling model, a new
      freshness gate that can skip live-baseline detection) and should go through its own
      IR1/IR2 pre-deployment state recheck before publication, exactly as v1.10.13 did.
