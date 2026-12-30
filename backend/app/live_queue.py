"""Persistent, fail-closed orchestration for the approved live scenario sequence."""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import math
import os
import re
import shlex
import shutil
import stat
import subprocess
import tempfile
import time
import uuid
from collections.abc import Callable, Mapping
from contextlib import suppress
from datetime import datetime, time as dt_time, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo
from typing import Any, Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.adaptive import ControllerPhase
from app.adaptive_runtime import ControllerSession, SessionStatus
from app.capture_orchestration import (
    REQUIRED_CAPTURE_CAPABILITIES,
    CaptureJob,
    load_scenario_metadata,
    parse_utc,
)
from app.decoys import (
    ROLLOUT_KINDS,
    VM_KINDS,
    DecoyRecord,
    CompositeDecoyExecutor,
    KubectlDecoyExecutor,
    VmDecoyBusy,
    held_excuses,
    VmDecoyExecutor,
    VmDecoyLeftChanged,
    build_schedule,
    cycle_seed,
    decoy_document,
    load_decoy_policy,
    partition_decoy_alarms,
)
from app.live_probes import _is_run_directory, _run_intervals, testbed_pods_not_ready
from app.pass_mode import (
    capture_enabled,
    golden_reset_enabled,
    inter_scenario_gap,
    isolation_checks_enabled,
    protection_window_enabled,
)
from app.preflight import (
    DOMAIN_REQUIRED_SIGNALS,
    VM_DOMAIN,
    AiJudge,
    PreflightVerdict,
    build_preflight_checks,
    evaluate_preflight,
)
from app.runner import ScenarioRunner, get_runner
from app.preflight_probe import vm_domain_probes
from app.vm_ops import current_pair_verdict, get_sms_ops, get_vm_ops
from app import seasonal_window
from app.controller import duration_seconds


ProcessRunner = Callable[..., subprocess.CompletedProcess[str]]

# Pauses and cycle restarts are the queue's operator-facing events. The root
# logger has no handler under uvicorn, so WARNING lands on stderr through
# logging.lastResort and therefore in `docker logs scenario-runner`.
logger = logging.getLogger("scenario_runner.live_queue")


# F03-G, F09-P and F11-G left this queue on 2026-07-27: the golden audit parked
# them (readiness=parked in testbed-services catalog.json), so compile-plan no
# longer yields live_allowed and the dispatcher would refuse them anyway.
LIVE_SCENARIO_ORDER = (
    "F01-R",
    "F01-H",
    "F06-R",
    "F07-H",
    "F08-H",
)
QUEUE_POLL_INTERVAL_SEC = 5
# restore-golden-state.sh result golden_sha256: sha256 of the restored golden dump.
_SHA256_HEX = re.compile(r"[0-9a-f]{64}")
# Daily normal-segment protection (spec §2.1): the 00:00-02:00 KST window is
# the shared clean prefix for every case captured that day, and the host cron
# dumps it at 02:20 KST. Injections must neither run inside the window nor
# start late enough that injection+recovery bleeds across midnight, so starts
# are deferred from 23:20 KST (max injection 30m + recovery margin) until the
# dump has landed at 02:30 KST.
PROTECTION_WINDOW_START_KST = dt_time(23, 20)
PROTECTION_WINDOW_END_KST = dt_time(2, 30)
# Start-time window (2026-12-10, testbed-services compile-plan START_CAP_KEY, START_FLOOR_KEY): a controller in the live
# registry may name the KST wall clock "HH:MM" after which its injection must not start (the cap) and the one before
# which it must not start (the floor), per KST day; a floor later than the cap is a window across midnight. The
# executors already refuse a live preflight or run outside it (testbed-services executor_common start_cap_refusal);
# the queue would read that as a failed run and restart the cycle, more 2h10m lead-ins that never land better. So the
# cycle queue reads the same window. Past the cap it pauses: before a cycle whose earliest injection (now + normal +
# buffer) is past it, at buffer end when now is past it, and when a run failed on the executor's refusal (its reason
# carries a key). Before the floor it holds the cycle start in cycle_reset for at most START_FLOOR_MAX_WAIT (the
# harness started it a little early: waiting costs that much idle time and keeps the day), and pauses when the floor
# is further off (a long hold would keep the whole queue, and every other scenario, waiting for hours).
START_CAP_KEY = "start_not_after_kst"
START_FLOOR_KEY = "start_not_before_kst"
START_WINDOW_KEYS = (START_FLOOR_KEY, START_CAP_KEY)
_START_CAP_PATTERN = re.compile(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]")


def start_window_position(floor: object, cap: object, at: datetime) -> tuple[str, datetime | None]:
    """Where an injection starting at ``at`` falls: ("inside", None), ("before_floor", that day's floor moment),
    ("after_cap", None) or ("unreadable", None). None for a bound means it is absent; a naive ``at`` is read as UTC
    like every runner timestamp. Bounds are inclusive."""
    for value in (floor, cap):
        if value is not None and (not isinstance(value, str) or not _START_CAP_PATTERN.fullmatch(value)):
            return "unreadable", None
    if at.tzinfo is None:
        at = at.replace(tzinfo=timezone.utc)
    local = at.astimezone(ZoneInfo("Asia/Seoul"))

    def bound(value: object) -> datetime | None:
        if value is None:
            return None
        text = str(value)
        return local.replace(hour=int(text[:2]), minute=int(text[3:]), second=0, microsecond=0)

    low, high = bound(floor), bound(cap)
    if low is not None and high is not None and low > high:
        return ("inside", None) if local >= low or local <= high else ("before_floor", low)
    if low is not None and local < low:
        return "before_floor", low
    if high is not None and local > high:
        return "after_cap", None
    return "inside", None


def start_cap_passed(cap: object, at: datetime) -> bool:
    """True when an injection starting at ``at`` would break the cap. An unreadable or absent cap counts as passed
    (fail closed)."""
    if cap is None:
        return True
    return start_window_position(None, cap, at)[0] != "inside"
# Functional readiness (capture self-check, lucida login, preflight signals)
# proves live connectivity, so a green result is trusted for a short TTL; any
# failure is re-probed on the next call for fast recovery.
FUNCTIONAL_READINESS_TTL_SEC = 300
# R6 preflight gate (spec-scenario-load R6, 2026-07-20): before injecting, the
# leading [t1-10m, t1] window must be clean. A dirty verdict re-checks every 5m;
# after PREFLIGHT_MAX_ATTEMPTS the scenario is skipped and the queue continues.
PREFLIGHT_RECHECK_INTERVAL = timedelta(minutes=5)
# 6, not 3 (2026-08-04). A destructive predecessor leaves the gate looking at an
# empty window rather than a broken path: F25-H OOM-kills commerce PostgreSQL, so
# for the minutes it takes to restart no order is recorded, and F23-R's
# baseline-business-success saw 0/0/1 PAID over its leading 5m while the path
# itself was healthy (15m total: 2093 PAID). That is a wait, not a skip — but
# 3 x 5m expired before the window refilled and the run was lost. Six attempts
# cover a stateful restart plus the refill; a genuinely dead path still fails,
# just 15 minutes later, which is cheap next to forfeiting a dataset case.
PREFLIGHT_MAX_ATTEMPTS = 6
PREFLIGHT_WINDOW_LEAD = timedelta(minutes=10)
# Buffer-end tunnel ping recheck (user decision 2026-12-29, its shape tb-master 2026-12-30). When tunnel_ping_lost
# still fails after the probe's 2026-12-24 procedure (10 pings, 20 at once on any loss: app.preflight_probe
# TUNNEL_PING_RETEST_READS), the gate waits this long and runs that whole procedure once more
# (VmDomainPreflightProbe.recheck_tunnel_ping); only a second failure restarts the cycle. 12-29 16:49 F82-R restarted
# on tunnel_ping_lost=2 (the 20 pings of that procedure) with the reads before and after mostly 0. No new threshold
# or ping count: lte 1 and 10 then 20 pings are the gate's and the procedure's own. The wait holds no coordinator lock
# or lease (no run is engaged at the buffer gate). It runs on the gate's worker thread inside this queue's tick, as
# the golden restore retry wait does; start, resume and cancel refuse a cycle_buffer queue anyway, so the tick lock
# only makes their refusal later.
TUNNEL_PING_RECHECK_DELAY_SEC = 90
TUNNEL_PING_LOST_CHECK = "tunnel_ping_lost"
# The readiness gate's probe is transport, not judgement (2026-08-04 batch): a
# partial poll makes build_preflight_checks raise by design ("fails closed"), and
# one such hiccup used to pause the whole 44-scenario queue on the first tick —
# the per-scenario gate above already rechecks 6 x 5m for the same condition.
# Give the batch-level gate the same slack: keep waiting while the probe alone is
# the blocker, and pause only if it stays broken for this long.
READINESS_PROBE_GRACE = timedelta(minutes=3)
# capture_self_check joins the probe here for the same reason, but only ever
# appears at all on a dataset pass (see _functional_readiness): a smoke pass
# exports nothing, so the capture chain is not a dependency it can fail on.
TRANSIENT_READINESS_CHECKS = frozenset({"preflight_signals", "capture_self_check"})
# Banking Oracle housekeeping (testbed-services scripts/oracle-maintenance.sh check, tb-ops
# root crontab). It writes last.json on every successful run and ALERT (one
# line per reason) while something needs a person: user data near the 12GB cap, a transfer
# pool or seed account below its floor. A queue must not start or continue past that, and a
# check that stopped succeeding is the same blind spot. A failed check (query error, Oracle down
# during an injection) leaves last.json as it was, so the limit is the check period twice plus an
# hour: one failed run does not block for hours, two in a row do. The period has one definition,
# the script's CHECK_PERIOD_HOURS: `oracle-maintenance.sh crontab` prints the cron line from it and
# check writes it into last.json as check_period_hours, which is read here. A last.json without
# the field (older script) gets the script's default, 6h, so 13h.
ORACLE_CHECK_NAME = "oracle_maintenance_check"
# oracle-maintenance.sh purge leaves PURGE_FAILED in the same directory the moment a purge cannot reach
# the Oracle container (v4 ORAFIX, Q25 answer 2): readiness is false at once instead of after the
# 13-hour staleness limit. The next purge that gets through removes it.
ORACLE_PURGE_FAILED_FILE = "PURGE_FAILED"
# Every app pod of the testbed namespaces Ready (app.live_probes.testbed_pods_not_ready). Judged only
# at injection start, where no scenario holds a pod down on purpose; never in readiness(), which is
# also read while an injection runs. Like the readiness probe grace above (review rv-orafix H1): the
# first not-Ready answer (or a list that failed) only holds the injection; the queue stays where it is
# and looks again at most every DOMAIN_PODS_RECHECK, and pauses only when the pods stayed not Ready for
# DOMAIN_PODS_GRACE. A liveness restart, one failed readiness period or one API timeout passes.
DOMAIN_PODS_CHECK_NAME = "domain_pods_ready"
DOMAIN_PODS_GRACE = READINESS_PROBE_GRACE
DOMAIN_PODS_RECHECK = timedelta(seconds=30)
# A hold is one unbroken wait only while the gate keeps being asked: a running hold looks again every
# DOMAIN_PODS_RECHECK (ticks every few seconds). When the last look is older than this, the queue left
# the gate another way meanwhile (protection-window deferral, cycle restart, a pause on another check
# and resume, an operator stop) and a new not-Ready answer starts a new grace (review rv-orafix R2-M1).
DOMAIN_PODS_HOLD_GAP = DOMAIN_PODS_RECHECK * 3
ORACLE_CHECK_DEFAULT_PERIOD = timedelta(hours=6)
# Traditional VM testbed (testbed-services docs/spec-testbed-vm-3tier.md §6-4 "버전 표류", §6-6 live_queue row): right
# before one of its injections, every VM runs what the install left (WAR and placed files match their install-time
# checksums, the role services are active, 66's helper is the repository's). The kubernetes counterpart is the
# image drift check; a decoy deployment (U7) or a cleanup that did not finish leaves exactly this. Never
# transient: a person has to put the file or the service back, so the queue pauses with what differs.
VM_DOMAIN_STATE_CHECK_NAME = "vm_domain_state"
# A held VM decoy is reverted this long after the recording window ends (review rv-t4u4 L-C: the capture exports the
# window's last second inclusively, so the operator login must not land on it).
HELD_REVERT_AFTER_CAPTURE_END = timedelta(seconds=60)
# Room a held decoy's guard must leave past the recording and its revert (review rv-t4u4 L-A).
HELD_GUARD_MARGIN = timedelta(seconds=600)
# The controller's default max_injection_duration (app.controller), for a manifest that leaves it out.
DEFAULT_MAX_INJECTION_SEC = 1200
# No manifest to read: the hour decoys.VM_DECOY_HELD_GUARD_AFTER_BUFFER_SEC gives the gate's holds and the injection.
UNKNOWN_MAX_INJECTION_SEC = 3600
# The scenario's domain decides its preflight probe, signal set and drift gate, so a domain that cannot be read
# (registry unreadable, no entry for the scenario) stops the injection with why (review rv-t4r3 M2).
SCENARIO_METADATA_CHECK_NAME = "scenario_metadata"


class TunnelPingRecheck:
    """The delayed tunnel ping recheck of one buffer-end gate (TUNNEL_PING_RECHECK_DELAY_SEC).

    ``apply`` runs between the probe's collect and the judgement, once per collect of the gate; the gate names the
    collect with ``stage`` before it (tb-master decisions 2026-12-30):

    - ``first``: the gate's first collect. Nothing happens unless tunnel_ping_lost fails. Then it waits once and runs
      the whole 2026-12-24 procedure again (the probe's ``recheck_tunnel_ping``: 10 pings, 20 at once on any loss).
      A recheck that passes the gate's own tunnel_ping_lost check sets ``recollect_due``: the first collect's other
      values are stale by the wait, so the gate collects again.
    - ``recollect``: that new collect. The probe reuses the recheck's tunnel reading instead of reading the tunnel
      again (no repeat), so the tunnel rows are the recheck's and every other row is new. Judged as is: open
      incidents alone go to the existing sweep path, any other failure restarts the cycle.
    - ``after_sweep``: the collect after the incident sweep, the existing sweep path (a new collect with its own
      tunnel reading, judged anew). Only recorded: an older pass never covers a newer fail (review-tunnel-c item 5),
      and there is no second wait. So a tunnel_ping_lost that first fails here (the first collect's tunnel passed,
      only open incidents failed) restarts the cycle at once with no late recheck, as before (review-tunnel-d).

    ``record`` keeps every collect (its time, its values, its tunnel rounds with their 10 and 20 pings) for the
    verdict and the reason; a failed recheck read counts as a failed recheck."""

    def __init__(
        self,
        *,
        delay_sec: float,
        sleep: "Callable[[float], None]",
        clock: "Callable[[], datetime] | None" = None,
    ) -> None:
        self.delay_sec = delay_sec
        self.sleep = sleep
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self.stage: Literal["first", "recollect", "after_sweep"] = "first"
        self.record: dict[str, Any] | None = None
        self.recollect_due = False

    def _at(self) -> str:
        return self.clock().astimezone(timezone.utc).replace(microsecond=0).strftime("%Y-%m-%dT%H:%M:%SZ")

    def apply(self, probe: object, observations: Mapping[str, float], domain: str | None) -> Mapping[str, float]:
        fails = self._fails(observations, domain)
        if self.stage == "recollect":
            # Stays as collected (its tunnel rows are the recheck's reading, nothing new was pinged).
            self.recollect_due = False
            if self.record is not None:
                self.record["recollect"] = {"at": self._at(), "observations": dict(observations)}
                logger.info("buffer-end preflight collected again after the tunnel recheck: %s", self.detail())
            return observations
        if self.stage == "after_sweep":
            # Its own reading decides (no override, no second wait); kept for the record.
            if self.record is not None and TUNNEL_PING_LOST_CHECK in observations:
                after = self._round(getattr(probe, "last_tunnel_ping", None), observations)
                self.record["after_sweep"] = {
                    **after, "at": self._at(), "passed": not fails, "observations": dict(observations)
                }
                logger.info("buffer-end tunnel ping after the sweep: %s", self.detail())
            return observations
        if not fails:
            return observations
        first = {
            **self._round(getattr(probe, "last_tunnel_ping", None), observations),
            "at": self._at(),
            "observations": dict(observations),
        }
        self.sleep(self.delay_sec)
        record: dict[str, Any] = {"first": first, "delay_sec": self.delay_sec}
        try:
            again = self._round(probe.recheck_tunnel_ping(), None)  # type: ignore[attr-defined]
            values = {"tunnel_ping_lost": again["tunnel_ping_lost"], "tunnel_ping_max_ms": again["tunnel_ping_max_ms"]}
        except Exception as error:
            record.update(recheck=None, passed=False, error=f"{type(error).__name__}: {error}"[:300], at=self._at())
        else:
            passed = not self._fails({**observations, **values}, domain)
            record.update(recheck={**again, "at": self._at()}, passed=passed)
            self.recollect_due = passed
        self.record = record
        logger.info("buffer-end tunnel ping recheck: %s", self.detail())
        return observations

    @staticmethod
    def _round(procedure: object, observations: Mapping[str, float] | None) -> dict[str, Any]:
        """One round of the procedure as the record keeps it: its 10 pings, its 20 (None when the 10 lost none) and
        the deciding values. Without the probe's procedure record (a probe that keeps none) only the deciding values
        of the collect are known; ten and twenty are then None."""
        if isinstance(procedure, Mapping):
            return {
                "ten": procedure.get("ten"),
                "twenty": procedure.get("twenty"),
                "tunnel_ping_lost": float(procedure["tunnel_ping_lost"]),
                "tunnel_ping_max_ms": float(procedure["tunnel_ping_max_ms"]),
            }
        if observations is None:
            raise TypeError(f"recheck_tunnel_ping answered {type(procedure).__name__}, not a procedure record")
        return {
            "ten": None,
            "twenty": None,
            "tunnel_ping_lost": float(observations["tunnel_ping_lost"]),
            "tunnel_ping_max_ms": float(observations.get("tunnel_ping_max_ms", float("nan"))),
        }

    @staticmethod
    def _fails(observations: Mapping[str, float], domain: str | None) -> bool:
        if TUNNEL_PING_LOST_CHECK not in observations:
            return False
        return any(
            check.name == TUNNEL_PING_LOST_CHECK and check.evaluate().status == "fail"
            for check in build_preflight_checks(observations, domain=domain)
        )

    @staticmethod
    def _round_detail(name: str, round_: Mapping[str, Any]) -> str:
        def pings(read: Mapping[str, Any]) -> str:
            max_ms = read.get("max_ms")
            shown = f"{max_ms:g}" if max_ms is not None else "none"
            return f"lost {read['lost']:g} of {read['sent']:g} max_ms {shown}"

        ten, twenty = round_.get("ten"), round_.get("twenty")
        if not ten:
            reads = "rounds not recorded"
        elif twenty:
            reads = f"{pings(ten)}, then {pings(twenty)}"
        else:
            # The 10 lost none, so the procedure read no 20 (the record keeps twenty: null).
            reads = f"{pings(ten)}, 20 not read (the 10 lost none)"
        return (
            f"{name} {reads} (tunnel_ping_lost={round_['tunnel_ping_lost']:g} "
            f"tunnel_ping_max_ms={round_['tunnel_ping_max_ms']:g})"
        )

    def detail(self) -> str:
        """Every collect of the gate, the tunnel rounds with their 10 and 20 pings, in one phrase for the queue reason
        and the log; empty when no recheck ran."""
        if self.record is None:
            return ""
        head = (
            "tunnel ping recheck: "
            + self._round_detail("first", self.record["first"])
            + f"; after {self.record['delay_sec']:g}s "
        )
        again = self.record.get("recheck")
        if again is None:
            return head + f"read failed ({self.record.get('error', '')})"
        verdict = "pass" if self.record["passed"] else "fail"
        text = head + self._round_detail("recheck", again) + f" ({verdict})"
        recollect = self.record.get("recollect")
        if recollect is not None:
            text += f"; collected again at {recollect['at']} with the recheck's tunnel reading"
        after = self.record.get("after_sweep")
        if after is not None:
            text += "; after the sweep " + self._round_detail("collect", after) + (
                " (pass)" if after["passed"] else " (fail)"
            )
        return text

    @property
    def waited(self) -> bool:
        return self.record is not None


def _held_decoy_meta(decoys: "list[DecoyRecord]") -> list[dict[str, object]]:
    """The VM decoys the gate accepted as «harmless decoy left changed» (D1 (b)), for preflight meta."""
    return [
        {"id": record.id, "node": record.node, "kind": record.kind, "changed_paths": list(record.changed_paths or []),
         "started_at": record.started_at, "revert": "after_recording"}
        for record in decoys if record.status == "held"
    ]


def _may_hold_change(record: DecoyRecord) -> bool:
    """A VM decoy whose change may still be on its VM: held through the recording, still rolling, or unsettled."""
    return record.node is not None and (record.status in ("held", "rolling") or bool(record.unsettled))


class ScenarioMetadataError(RuntimeError):
    """The scenario's metadata entry (its domain) cannot be read."""


def oracle_check_max_age(period: timedelta) -> timedelta:
    return period * 2 + timedelta(hours=1)


ORACLE_CHECK_MAX_AGE = oracle_check_max_age(ORACLE_CHECK_DEFAULT_PERIOD)

# Traditional 3-tier testbed (civil-petition, testbed-services docs/spec-testbed-vm-3tier.md §2-3, §6-4,
# §13-12): the main table is held at a row cap by a nightly archive batch. When that batch stops
# keeping up, the domain's normal period drifts (the baseline moves), so no injection may start
# (review-session answer Q22 addendum 2, 2026-11-17: block before the run, not after).
#   - two nightly archive windows in a row closed with no "ok" (review-session answer Q22 addendum 2:
#     "48h = does not tolerate two nightly failures in a row", counted in batch windows; command-session
#     decision 2026-11-17 after review rv-t2c M3). A window counts as missed when its timer time is after
#     the last ok and its end has passed by the time the db01 line was read ("at"). Counting windows,
#     not hours, keeps the meaning and does not trip during the catch-up run after one failure (a plain
#     48h age crossed 02:22 while that run finished at 02:24 and the next line came at 02:35). The
#     timer time, window end and zone come with the db01 line ("archive_schedule", from the app settings).
#     After two failures the block starts with the first line read after the second window's end.
#   - the petition rows exceed the cap + the design daily writes x 2.5 (review-session answer Q24 (c)): one
#     failed night still passes (at most cap + 2 days of writes before the next run), two in a row block
#     the next day, the same "two in a row" meaning as the window condition. The limit is not written here:
#     the db01 line carries it ("rows_limit"), computed at install from the load settings
#     (civil-petition/deploy/tools/design_load.py), and the runner records it with each run.
# Input: a light db01 read on a fixed 30-minute timer that runs from normal operation on, unrelated to
# injections (civil-petition/deploy/templates/db/pg-table-stats: the statistics estimate n_live_tup and
# the last ok archive time, lock_timeout 200ms below deadlock_timeout, statement_timeout 1s, no table scan
# and no lock on the petition table; review rv-t2c M2). Tying the read to the preflight would put its
# db01 server-log lines minutes before every injection. The runner fetches that one JSON line with its
# periodic read over the always-open ssh connection (a file read, no database session) into last.json.
# This check only reads that file, so readiness() may run as often as the queue polls without touching
# db01. The line's own read time ("at") must be recent, or the check cannot say anything and blocks. The
# limit means "two timer runs missed" (review rv-t2c L14): lines come every 30 minutes and the runner
# fetches every 5, so a normal age is up to about 35 minutes and one missed run makes it up to about 65;
# 75 minutes blocks only once a second run is also missing (and stays under the 90 of a third).
# Default 75 minutes, PETITION_ARCHIVE_STATE_MAX_AGE_SEC overrides. Off unless the directory is configured.
# 119 load gate (questions.md Q44 answer, task 1): when other load on 119's host pushes it, its pollers fall behind
# and write false DOWNs into a recording (11-25 21:57:59 the router read DOWN for 44 s at CPU 84.7 %, load 15.5 ~
# 23.4 on 8 vCPUs). Right before an injection the injection is held (not dirty, not a pause; the gate looks again)
# when one of three stayed up through the last 10 minutes: CPU user + system (10-minute average) 95 %, the 1-minute
# load average (its lowest value in the window, so it was up the whole time) 32 (4 per vCPU), or steal (10-minute
# average) 10 %. Review-session thresholds (board 11-27 12:0x, 12:1x, LG2.md): after P4 the first ones (80 %, a
# load peak of 20) held 41.8 % of windows; steal catches the real cause, 104 taking CPU from 119. A failed read holds.
MONITORING_LOAD_CHECK_NAME = "monitoring_load"
MONITORING_CPU_MAX_PCT = 95.0
MONITORING_LOAD1_MAX = 32.0
MONITORING_STEAL_MAX_PCT = 10.0
MONITORING_LOAD_RECHECK = timedelta(seconds=30)
ARCHIVE_STATE_CHECK_NAME = "petition_archive_state"
# The same check on the S testbed's dbsvr01 (S design §7-4 보관 배치 상태: same timer, same file, same verdict).
ARCHIVE_STATE_SMS_CHECK_NAME = "petition_sms_archive_state"
ARCHIVE_STATE_MISSED_WINDOWS_LIMIT = 2
ARCHIVE_STATE_DEFAULT_MAX_FACTS_AGE = timedelta(minutes=75)


def _parse_z(value: object, field: str) -> datetime:
    if not isinstance(value, str) or not value:
        raise ValueError(f"{field} is missing")
    return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(timezone.utc)


class ArchiveScheduleMismatch(ValueError):
    """The db01 line's schedule is self-contradictory (timer zone vs window zone)."""


def missed_archive_windows(last_ok: datetime, observed_at: datetime, schedule: Mapping[str, Any]) -> int:
    """Nightly archive windows whose timer time is after ``last_ok`` and whose end is at or before
    ``observed_at`` (the db01 read time): runs that should have ended with an ok and did not."""
    zone = ZoneInfo(str(schedule["zone"]))
    timer_zone = schedule.get("timer_zone")
    if timer_zone != schedule["zone"]:
        # Review rv-t2c L15: the timer unit runs on its own calendar zone; if it differs from the app's
        # window zone the windows counted here are not the ones the batch runs in.
        raise ArchiveScheduleMismatch(
            f"archive timer zone {timer_zone!r} != app window zone {schedule['zone']!r}: missed windows cannot be counted"
        )
    timer = dt_time.fromisoformat(str(schedule["timer"]))
    end = dt_time.fromisoformat(str(schedule["window_end"]))
    day = last_ok.astimezone(zone).date() - timedelta(days=1)
    last_day = observed_at.astimezone(zone).date()
    missed = 0
    while day <= last_day:
        start_at = datetime.combine(day, timer, tzinfo=zone)
        end_at = datetime.combine(day if end > timer else day + timedelta(days=1), end, tzinfo=zone)
        if start_at > last_ok and end_at <= observed_at:
            missed += 1
        day += timedelta(days=1)
    return missed


def _check_rows_limit(limit_doc: Mapping[str, Any]) -> int:
    """The limit the db01 line carries, checked against its own parts (review rv-t2c L11): a hand-edited
    line or a broken render must not slip an arbitrarily large limit past the check."""
    limit, keep, daily, days = (limit_doc[key] for key in ("limit", "keep_rows", "design_daily_writes", "days"))
    for name, value in (("limit", limit), ("keep_rows", keep), ("design_daily_writes", daily)):
        if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
            raise ValueError(f"rows_limit.{name} is not a positive integer: {value!r}")
    if not isinstance(days, (int, float)) or isinstance(days, bool) or not 0 < days <= 7:
        raise ValueError(f"rows_limit.days is out of range: {days!r}")
    expected = keep + math.ceil(daily * days)
    if limit != expected or not keep < limit:
        raise ValueError(f"rows_limit.limit {limit} != keep_rows {keep} + ceil({daily} x {days}) = {expected}")
    return limit


def archive_state_verdict(
    facts: Mapping[str, Any],
    now: datetime,
    *,
    max_facts_age: timedelta = ARCHIVE_STATE_DEFAULT_MAX_FACTS_AGE,
) -> tuple[bool, str]:
    """(passes, detail) for one db-facts.sh line. Raises on an unreadable document."""
    at = _parse_z(facts.get("at"), "at")
    db = facts["db"]
    rows = db["rows"]["petition"]
    if not isinstance(rows, int) or isinstance(rows, bool):
        raise ValueError(f"rows.petition is not an integer: {rows!r}")
    limit_doc = facts["rows_limit"]
    limit = _check_rows_limit(limit_doc)
    schedule = facts["archive_schedule"]
    now = now.astimezone(timezone.utc)
    facts_age = now - at
    if facts_age > max_facts_age:
        return False, (
            f"db facts are stale: read at {facts['at']}, {int(facts_age.total_seconds() // 60)}m ago, "
            f"limit {int(max_facts_age.total_seconds() // 60)}m (the periodic db01 read stopped)"
        )
    reasons: list[str] = []
    last_ok = db.get("last_archive_ok")
    if schedule.get("timer_zone") != schedule["zone"]:
        reasons.append(
            f"archive timer zone {schedule.get('timer_zone')!r} != app window zone {schedule['zone']!r} "
            "(the nightly windows cannot be counted)"
        )
    elif last_ok is None:
        reasons.append("no archive batch has ever finished ok")
    else:
        missed = missed_archive_windows(_parse_z(last_ok, "last_archive_ok"), at, schedule)
        if missed >= ARCHIVE_STATE_MISSED_WINDOWS_LIMIT:
            reasons.append(
                f"last archive ok at {last_ok}, {missed} nightly windows ({schedule['timer']}-"
                f"{schedule['window_end']} {schedule['zone']}) closed since without an ok "
                f"(limit {ARCHIVE_STATE_MISSED_WINDOWS_LIMIT}: two nightly runs in a row did not finish)"
            )
    if rows > limit:
        reasons.append(
            f"petition rows {rows} > {limit} (cap {limit_doc.get('keep_rows')} + design daily writes "
            f"{limit_doc.get('design_daily_writes')} x {limit_doc.get('days')})"
        )
    if reasons:
        return False, "; ".join(reasons)
    return True, f"petition rows {rows} <= {limit}, last archive ok {last_ok}"


def capture_contract_check(script: Path) -> tuple[bool, str]:
    """Does the capture script this container runs accept every flag the runner passes?

    v4 CAPMETA review M1: deploying the runner before testbed-services' capture (or
    replacing the capture on the host without recreating the container, whose single-file
    bind mount keeps the old inode) makes the first capture die on "unknown argument" and
    loses a three-hour cycle. Not transient: it needs a deploy, so the queue does not start
    or resume until it holds.
    """
    try:
        result = subprocess.run([str(script), "--capabilities"], capture_output=True, text=True, timeout=30)
    except Exception as error:
        return False, f"cannot ask the capture script for its capabilities: {type(error).__name__}: {error}"
    offered: set[str] = set()
    if result.returncode == 0:
        for line in result.stdout.splitlines():
            if line.startswith("capabilities:"):
                offered.update(line[len("capabilities:"):].split())
    lacking = sorted(REQUIRED_CAPTURE_CAPABILITIES - offered)
    if not lacking:
        return True, ""
    return False, (
        f"capture script {script} lacks {', '.join(lacking)} that this runner passes; deploy testbed-services "
        "capture-eval-case.sh first, then recreate the runner container (a single-file bind mount keeps the "
        "old file until then)"
    )


def _tail(text: str, limit: int = 200) -> str:
    """Last line of a failed probe's output, short enough to live in `reason`."""
    lines = [line.strip() for line in (text or "").splitlines() if line.strip()]
    return lines[-1][:limit] if lines else "no output"
# Scenario spacing contract v2 (spec-scenario-load R6, 2026-07-20): the old 2h
# inter-scenario clean window is replaced by a minimum 30m gap between the
# previous t2 and the next t1, with the 2-layer preflight gate deciding
# cleanliness of the [t1-10m, t1] window.
#
# 30m is not a preference: the capture window is [t1-10m, t2+20m], so anything
# under POST_WINDOW + PRE_WINDOW overlaps the neighbouring case, and each
# manifest's baseline.clean_window enforces it again with a ge=1800 floor.
# Lowering only this value does not shorten a dataset pass — it just moves the
# rejection to the runner's isolation gates (measured 2026-07-31: 15m blocked
# every start with check_failed:clean-window + scenario_overlap).
#
# The gap is a property of the pass, so it lives in app.pass_mode.
# Mode-aware retry wait (2026-07-20): a calibration retry after a short, cleanly
# recovered failure does not need the full evaluation-grade 2h lead-in purity.
RETRY_CLEAN_WINDOW_CALIBRATION = timedelta(minutes=30)
RETRY_SHORT_INJECTION = timedelta(minutes=5)
MAX_TRANSIENT_AUTO_RETRIES = 2
TRANSIENT_AUTO_RETRY_REASONS = frozenset(
    {"safety_observation_unavailable", "decision_observation_unavailable"}
)
# profile apply failures are mechanical transients (kubectl conflict/timeout classes);
# reason carries a detail suffix, so these are matched by prefix. Seen: F09-P run
# 2333e298 paused overnight-capable queue on a one-shot kubectl conflict (2026-07-20).
TRANSIENT_AUTO_RETRY_PREFIXES = ("profile_apply_failed:",)

# Continuous-cycle capture contract v3 (spec-eval-data-capture §2.2, 2026-07-24).
# A case == one cycle on a real continuous time axis:
#   cycle_reset -> cycle_normal(2h) -> cycle_buffer(10m) -> running[t1,t2]
#     -> cycle_cooldown(30m) -> waiting_capture([cycle_start, t2+30m]).
# Enabled only when CYCLE_MODE=1; otherwise the v2 daily-segment queue above is
# preserved unchanged.
#
# Which scenarios a cycle run covers is NOT decided here. Both queues read the
# one approved list in the controller registry, so a scenario promoted (or
# retired) is promoted for both. This used to be a hardcoded tuple of the first
# seven v3 subjects, which silently became a second, staler answer to "the
# catalogue" as the registry grew to 44 — a v3 capture would have covered seven
# and reported success, with nothing in the repo able to notice the other 37
# were missing. CYCLE_SCENARIOS still narrows a run for a targeted recapture,
# but only to scenarios the registry has already approved.
def _cycle_duration(env_name: str, default: timedelta) -> timedelta:
    """Contract v3 phase length, overridable in seconds for shortened smoke
    cycles (capture derives its window from phases.json, so shortened cycles
    stay internally consistent). Production leaves these unset."""
    raw = os.environ.get(env_name, "").strip()
    if not raw:
        return default
    seconds = int(raw)
    if seconds <= 0:
        raise ValueError(f"{env_name} must be a positive integer of seconds: {raw}")
    return timedelta(seconds=seconds)


CYCLE_NORMAL_DURATION = _cycle_duration("CYCLE_NORMAL_SEC", timedelta(hours=2))
CYCLE_BUFFER_DURATION = _cycle_duration("CYCLE_BUFFER_SEC", timedelta(minutes=10))
CYCLE_COOLDOWN_DURATION = _cycle_duration("CYCLE_COOLDOWN_SEC", timedelta(minutes=30))
# How long the cycle start may be held for a controller's start floor (START_FLOOR_KEY above); further off, it pauses.
START_FLOOR_MAX_WAIT = _cycle_duration("START_FLOOR_MAX_WAIT_SEC", timedelta(hours=1))
# Same-scenario cycle restarts are bounded to break infinite loops: two
# consecutive restarts are allowed, the third pauses (spec §2.2 resume table).
MAX_CYCLE_RESTARTS = 2
# Capture-only retry on resume (2026-11-13 CAPFIX, rule fixed 2026-11-16). A run
# whose injection succeeded but whose capture failed terminally can be captured
# again only while 119 still holds every row of its window. The capture script
# reads, for that window, the retention (TTL) of every ClickHouse table it would
# take (``capture-eval-case.sh --retention-check``: the v3 fixed tables and the
# discovered ones, lucida_selfsystem included). A retry is allowed while the window
# start is younger than the shortest TTL minus this margin, which covers the
# capture's own run time and its scheduler retries.
CAPTURE_RETRY_TTL_MARGIN = _cycle_duration("CAPTURE_RETRY_TTL_MARGIN_SEC", timedelta(hours=6))


def _non_negative_seconds(env_name: str, default: timedelta) -> timedelta:
    raw = os.environ.get(env_name, "").strip()
    if not raw:
        return default
    seconds = int(raw)
    if seconds < 0:
        raise ValueError(f"{env_name} must be zero or a positive number of seconds: {raw}")
    return timedelta(seconds=seconds)


# Bound used only when the retention check itself could not run (old capture
# script, ClickHouse unreachable). It must stay below the shortest TTL seen on
# 119: 1 day (lucida.kcm_flow_pod_edges_local and four lucida_selfsystem tables,
# 2026-11-16 reading), less the margin above, so 12h. 0 refuses every retry
# whose retention could not be read.
CAPTURE_RETRY_FALLBACK_MAX_AGE = _non_negative_seconds(
    "CAPTURE_RETRY_FALLBACK_MAX_AGE_SEC", timedelta(hours=12)
)
# CH 밖에서 캡처가 담는 시계열 저장소의 보존(2026-11-16 CAPFIX 6회차, 재리뷰 하 5). VictoriaMetrics 는 119 에서
# -retentionPeriod=7d(2026-11-13 읽기). CH 표의 TTL 과 함께 가장 짧은 쪽을 상한으로 쓴다. 담는 CH 표에 TTL 이
# 하나도 없을 때도 이 값이 상한이 된다. 보존을 바꾸면 환경변수로 맞춘다.
CAPTURE_RETRY_VM_RETENTION = _cycle_duration("CAPTURE_RETRY_VM_RETENTION_SEC", timedelta(days=7))

QueuePhase = Literal[
    "idle",
    "running",
    "waiting_capture",
    "waiting_clean_window",
    "paused",
    "completed",
    # v3 continuous-cycle phases (CYCLE_MODE only).
    "cycle_reset",
    "cycle_normal",
    "cycle_buffer",
    "cycle_cooldown",
]

# Phases in which the background worker loop must keep ticking.
ACTIVE_PHASES = frozenset(
    {
        "running",
        "waiting_capture",
        "waiting_clean_window",
        "cycle_reset",
        "cycle_normal",
        "cycle_buffer",
        "cycle_cooldown",
    }
)


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class LiveQueueState(StrictModel):
    schema_version: Literal[1] = 1
    queue_id: str | None = None
    scenario_ids: list[str] = Field(default_factory=lambda: list(LIVE_SCENARIO_ORDER))
    phase: QueuePhase = "idle"
    next_index: int = Field(default=0, ge=0)
    current_scenario_id: str | None = None
    current_run_id: str | None = None
    completed_run_ids: list[str] = Field(default_factory=list)
    auto_retry_counts: dict[str, int] = Field(default_factory=dict)
    # Run whose capture alone is being retried after an operator resume (cycle
    # mode). Set by resume, cleared when that capture completes or the queue moves
    # on; the capture tick names a second failure as a retry failure.
    pending_retry_capture_run_id: str | None = None
    last_auto_retry_reason: str | None = None
    first_gate_passed: bool = False
    catalog_snapshot_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    clean_window_not_before: str | None = None
    # R6 preflight gate state for the scenario currently awaiting injection.
    preflight_attempts: int = Field(default=0, ge=0, le=PREFLIGHT_MAX_ATTEMPTS)
    preflight_retry_not_before: str | None = None
    skipped_scenario_ids: list[str] = Field(default_factory=list)
    reason: str | None = None
    # Phase the queue was in when it paused (2026-11-16). The capture-only retry
    # applies only to a pause taken while waiting for the capture.
    paused_from_phase: str | None = None
    started_at: str | None = None
    updated_at: str | None = None
    # --- v3 continuous-cycle state (CYCLE_MODE only; all default to the v2 no-op) ---
    cycle_mode: bool = False
    cycle_started_at: str | None = None
    cycle_buffer_started_at: str | None = None
    phase_started_at: str | None = None
    # Scheduled end of the current timed phase; monitoring uses this for stall
    # detection. None while injection runs (the controller watchdog owns that).
    expected_transition_at: str | None = None
    cycle_restart_counts: dict[str, int] = Field(default_factory=dict)
    cycle_golden_id: str | None = None
    cycle_golden_sha256: str | None = None
    # Golden stream generation the restore put back and whether the observer could
    # still boot-load it (Q19 B): {generation, boot_load_until, restored_at, valid}.
    cycle_golden_stream: dict[str, Any] | None = None
    # Injection and outage cells inside the restore's 21-day seasonal backfill
    # window (Q19 A, app.seasonal_window). None when no golden restore ran.
    cycle_seasonal_window: dict[str, Any] | None = None
    # Decoy deployments planned for the current cycle (U7). Empty when the
    # feature is off or the cycle drew zero decoys; seed is None only when off.
    cycle_decoy_seed: int | None = None
    cycle_decoy_policy_sha256: str | None = None
    cycle_decoys: list[DecoyRecord] = Field(default_factory=list)

    @model_validator(mode="after")
    def fixed_sequence(self) -> "LiveQueueState":
        if set(self.skipped_scenario_ids) - set(self.scenario_ids):
            raise ValueError("skipped scenarios must reference queued scenarios")
        # The frozen eight-scenario prefix is a v2-queue invariant. The v3 cycle
        # queue runs its own (13-scenario) re-capture list, so the prefix check
        # is scoped to non-cycle queues.
        if (
            not self.cycle_mode
            and self.scenario_ids[: len(LIVE_SCENARIO_ORDER)] != list(LIVE_SCENARIO_ORDER)
        ):
            raise ValueError("live queue must preserve the approved eight-scenario prefix")
        if len(self.scenario_ids) != len(set(self.scenario_ids)):
            raise ValueError("live queue scenario ids must be unique")
        if set(self.cycle_restart_counts) - set(self.scenario_ids):
            raise ValueError("cycle restart counts must reference queued scenarios")
        if len(self.completed_run_ids) > self.next_index:
            raise ValueError("completed runs cannot exceed the queue cursor")
        if set(self.auto_retry_counts) - set(self.scenario_ids):
            raise ValueError("auto retry counts must reference queued scenarios")
        if any(
            isinstance(count, bool) or count < 0 or count > MAX_TRANSIENT_AUTO_RETRIES
            for count in self.auto_retry_counts.values()
        ):
            raise ValueError("auto retry count is outside the approved bound")
        if self.queue_id is not None and self.catalog_snapshot_sha256 is None:
            raise ValueError("active queue requires a manifest snapshot digest")
        return self


class Clock(Protocol):
    def now(self) -> datetime: ...


class SystemClock:
    def now(self) -> datetime:
        return datetime.now(timezone.utc)


class PreflightProbe(Protocol):
    """Fetch the R6 deterministic signals for the leading [t1-10m, t1] window.

    Production implementations read the existing observation adapters
    (loadgen_summary / http_probe / prometheus / database / alarm). The returned
    mapping is fed to ``build_preflight_checks``; it must contain every key in
    ``preflight.R6_REQUIRED_SIGNALS`` or the gate fails closed.
    """

    def collect(self, *, now: datetime) -> Mapping[str, float]: ...


class OperationalReadiness(StrictModel):
    ready: bool
    checks: dict[str, bool]
    missing: list[str]
    # Why a functional check failed. The probes swallow their exception to keep a
    # boolean contract; without the text a paused batch says only which check
    # failed, never why (2026-08-04 batch: "preflight_signals" with no trace).
    details: dict[str, str] = Field(default_factory=dict)


class LiveScenarioQueue:
    """Run the fixed live sequence, never advancing past weak evidence."""

    def __init__(
        self,
        runner: ScenarioRunner,
        state_path: Path,
        *,
        clock: Clock | None = None,
        poll_interval_sec: float = QUEUE_POLL_INTERVAL_SEC,
        required_paths: dict[str, Path] | None = None,
        required_env: tuple[str, ...] = (
            "COMMERCE_DB_PASSWORD",
            "PG_PASSWORD",
            "CH_PASSWORD",
            "MODEL_SNAPSHOT_SSH_TARGET",
        ),
        scenario_registry_path: Path | None = None,
        manifest_root: Path | None = None,
        preflight_probe: "PreflightProbe | None" = None,
        preflight_ai_judge: AiJudge | None = None,
        functional_readiness_enabled: bool = False,
        golden_reset_enabled: bool = False,
        golden_store_root: Path | None = None,
        restore_script: Path | None = None,
        restore_runner: "ProcessRunner | None" = None,
        cycle_mode: bool = False,
        cycle_scenario_ids: tuple[str, ...] = (),
        cycle_health_probe: "Callable[[], str | None] | None" = None,
        topology_collector_factory: "Callable[[Path], object] | None" = None,
        decoy_policy_path: Path | None = None,
        decoy_executor: object | None = None,
        decoy_seed_base: str = "testbed-v4-decoy",
        oracle_check_state_dir: Path | None = None,
        oracle_check_max_age: timedelta | None = None,
        archive_state_dir: Path | None = None,
        archive_state_max_facts_age: timedelta = ARCHIVE_STATE_DEFAULT_MAX_FACTS_AGE,
        domain_pods_probe: "Callable[[], str | None] | None" = None,
        domain_preflight_probes: "Mapping[str, PreflightProbe] | None" = None,
        vm_domain_state: "Callable[[], str | None] | None" = None,
        vm_domain_states: "Mapping[str, Callable[..., str | None]] | None" = None,
        sms_archive_state_dir: Path | None = None,
        vm_pair_state: "Callable[[], dict[str, Any]] | None" = None,
        monitoring_load_probe: "Callable[[], dict[str, float]] | None" = None,
        monitoring_load_peak: "Callable[[datetime, datetime], dict[str, Any]] | None" = None,
        monitoring_cpu_max_pct: float = MONITORING_CPU_MAX_PCT,
        monitoring_load1_max: float = MONITORING_LOAD1_MAX,
        monitoring_steal_max_pct: float = MONITORING_STEAL_MAX_PCT,
    ) -> None:
        self.runner = runner
        # Per-domain preflight probes (spec-testbed-vm-3tier §6-4): a scenario of a domain listed here is judged on
        # that domain's signal set (app.preflight DOMAIN_REQUIRED_SIGNALS). A scenario of a domain that has its own
        # set but no probe here fails the gate (never judged on another domain's signals).
        self.domain_preflight_probes = dict(domain_preflight_probes or {})
        # VM testbed drift and service state right before one of its injections (VM_DOMAIN_STATE_CHECK_NAME):
        # None while the VMs run what the install left, else what differs. None (no callable) leaves it out.
        self.vm_domain_state = vm_domain_state
        # The same gate for every other VM testbed, by domain (S: its own VMs and records, ST4).
        self.vm_domain_states = dict(vm_domain_states or {})
        # S design §2-4 condition 1 (T and S run the same software): read with each VM-testbed run and kept in its
        # run folder as pair.json (pair true or false and why; a held decoy's file excused as in the drift gate).
        # Never a gate. None leaves it out.
        self.vm_pair_state = vm_pair_state
        # 119 load right before an injection (MONITORING_LOAD_* above): None leaves it out (unit tests).
        self.monitoring_load_probe = monitoring_load_probe
        self.monitoring_load_peak = monitoring_load_peak
        self.monitoring_cpu_max_pct = monitoring_cpu_max_pct
        self.monitoring_load1_max = monitoring_load1_max
        self.monitoring_steal_max_pct = monitoring_steal_max_pct
        self._monitoring_looked: datetime | None = None
        self._monitoring_reading: dict[str, Any] | None = None
        # None while every testbed app pod is Ready, else what is not. None (no probe) leaves the
        # check out (unit tests, older deployments). Called only right before an injection starts.
        self.domain_pods_probe = domain_pods_probe
        # First time the pods were seen not Ready in the current hold, the last look, and what it said.
        self._domain_pods_since: datetime | None = None
        self._domain_pods_looked: datetime | None = None
        self._domain_pods_detail: str | None = None
        # Where oracle-maintenance.sh check leaves last.json and ALERT (mounted read-only).
        # None leaves the check out of readiness (unit tests, older deployments).
        self.oracle_check_state_dir = oracle_check_state_dir
        self.oracle_check_max_age = oracle_check_max_age
        # Where the civil-petition db01 facts (last.json) land. None leaves the check out.
        self.archive_state_dir = archive_state_dir
        # The S testbed's dbsvr01 facts (same file, same verdict, its own check name). None leaves it out.
        self.sms_archive_state_dir = sms_archive_state_dir
        self.archive_state_max_facts_age = archive_state_max_facts_age
        # v3 continuous-cycle mode (off by default; v2 behaviour preserved).
        self.cycle_mode = cycle_mode
        self.cycle_scenario_ids = cycle_scenario_ids
        # Returns an error string when the AI stack / stores are unhealthy during
        # the normal lead-in, else None. Default: always healthy (unit tests).
        self.cycle_health_probe = cycle_health_probe
        # Builds a per-cycle topology snapshot collector at a bundle dir. None
        # disables periodic topology capture (default; unit tests without it).
        self.topology_collector_factory = topology_collector_factory
        self._topology_collector: object | None = None
        # Decoy deployments (U7): cycle mode only, and only when a policy file is
        # wired. The executor is built from the policy unless a test injects one.
        self.decoy_policy_path = decoy_policy_path if cycle_mode else None
        self._decoy_executor = decoy_executor
        self.decoy_seed_base = decoy_seed_base
        self.state_path = state_path
        self.clock = clock or SystemClock()
        self.poll_interval_sec = poll_interval_sec
        # When no probe is wired the R6 preflight gate is inert (older callers).
        self.preflight_probe = preflight_probe
        self.preflight_ai_judge = preflight_ai_judge
        # Opt-in (production only): live end-to-end dependency proof at queue
        # start — unit tests keep the cheap path.
        self.functional_readiness_enabled = functional_readiness_enabled
        self.golden_reset_enabled = golden_reset_enabled
        self.golden_store_root = golden_store_root or Path(
            os.environ.get("GOLDEN_STORE_ROOT", "/data/eval-cases/goldens")
        )
        self.restore_script = restore_script or Path(
            os.environ.get("RESTORE_SCRIPT", "/opt/lucida/restore-golden-state.sh")
        )
        self._restore_runner = restore_runner or subprocess.run
        # The observer refills its 168-cell stream buckets from this many days of
        # VM history at boot; keep in step with its STREAM_ANOMALY_SEASONAL_BACKFILL_DAYS.
        self.seasonal_backfill_days = int(
            os.environ.get("STREAM_ANOMALY_SEASONAL_BACKFILL_DAYS", seasonal_window.DEFAULT_DAYS)
        )
        # Ledger of observation outages (testbed-services registry), read per cycle.
        self.observation_outages_path = Path(
            os.environ.get("OBSERVATION_OUTAGES_PATH", str(seasonal_window.DEFAULT_OUTAGES_PATH))
        )
        # Settle delay before the single golden-restore retry; injected runners
        # (tests) get no artificial wait.
        self.restore_retry_delay_sec = 30 if restore_runner is None else 0
        # The buffer-end tunnel ping recheck's wait (TunnelPingRecheck); tests replace the sleep.
        self.tunnel_ping_recheck_delay_sec: float = TUNNEL_PING_RECHECK_DELAY_SEC
        self._sleep: Callable[[float], None] = time.sleep
        self.required_paths = required_paths or {
            "kubeconfig": Path("/root/tb-kubeconfig"),
            "ssh_key": Path("/root/.ssh/tb_key"),
            "ssh_known_hosts": Path("/root/.ssh/known_hosts"),
            "trusted_dispatcher": runner.dispatcher_path,
            "trusted_catalog": runner.catalog_path,
            "capture_script": runner.capture_scheduler.invoker.capture_script,
            "docker_socket": Path("/var/run/docker.sock"),
        }
        self.required_env = required_env
        self.scenario_registry_path = scenario_registry_path
        self.manifest_root = manifest_root
        self._lock = asyncio.Lock()
        self._task: asyncio.Task | None = None
        # The loop that owns the topology collector task. Ticks run their
        # blocking work on worker threads, and those must hand loop-bound calls
        # (create_task) back to it.
        self._event_loop: asyncio.AbstractEventLoop | None = None
        # True while a tick has decided to restore or inject and is doing the
        # blocking part on a worker thread. The manual run route refuses
        # meanwhile: with the loop free, a web "run" used to land between the
        # queue's busy check and its own start (review R3).
        self.injection_reserved = False
        self._functional_cache: tuple[datetime, dict[str, bool]] | None = None
        self._functional_details: dict[str, str] = {}
        # Reason the last lingering-incident sweep was refused (None = no refusal).
        self.last_sweep_error: str | None = None
        # First tick at which the probe alone blocked readiness; None while ready.
        self._probe_grace_since: datetime | None = None

    def snapshot(self) -> LiveQueueState:
        if not self.state_path.is_file():
            return LiveQueueState()
        return LiveQueueState.model_validate_json(self.state_path.read_text(encoding="utf-8"))

    def readiness(self) -> OperationalReadiness:
        checks: dict[str, bool] = {}
        for name, path in self.required_paths.items():
            if name == "docker_socket":
                checks[name] = path.exists() and stat.S_ISSOCK(path.stat().st_mode)
            else:
                checks[name] = path.is_file() and os.access(path, os.R_OK)
        for name in self.required_env:
            checks[f"env:{name}"] = bool(os.environ.get(name))
        try:
            # Cycle mode freezes its own 13-scenario contract; the v2 live
            # registry contract must not gate it (registry edits for other
            # work would otherwise block the cycle queue).
            if self.cycle_mode:
                self._cycle_contract()
            else:
                self._queue_contract()
            checks["live_manifest_snapshot"] = True
        except Exception:
            checks["live_manifest_snapshot"] = False
        coordinator = self.runner.coordinator.snapshot()
        checks["coordinator_clean"] = (
            coordinator.active_lease is None and coordinator.dirty_run is None
        )
        checks["runner_idle"] = not self.runner.is_busy
        checks.update(self._functional_readiness())
        oracle_checks, oracle_details = self._oracle_check_readiness()
        checks.update(oracle_checks)
        archive_checks, archive_details = self._archive_state_readiness()
        checks.update(archive_checks)
        missing = sorted(name for name, passed in checks.items() if not passed)
        details = {
            name: text
            for name, text in {**self._functional_details, **oracle_details, **archive_details}.items()
            if name in missing
        }
        return OperationalReadiness(
            ready=not missing, checks=checks, missing=missing, details=details
        )

    def _oracle_check_readiness(self) -> tuple[dict[str, bool], dict[str, str]]:
        """Read the banking Oracle check's last result; ALERT or a stale result blocks.

        Not a probe: the file is the check's own verdict, written by cron on tb-ops.
        PURGE_FAILED present (the last purge could not reach the container) -> blocked at once.
        ALERT present -> blocked with its reasons. No last.json, or one older than
        the limit (check period from last.json x 2 + 1h, or ``oracle_check_max_age`` when
        set; two failed or missed runs) -> blocked as stale. Never
        transient: these need a person (seed-restore, capacity, crontab). Checked where
        readiness is: start, resume, and a non-cycle queue's tick between scenarios.
        """
        if self.oracle_check_state_dir is None:
            return {}, {}
        name = ORACLE_CHECK_NAME
        alert = self.oracle_check_state_dir / "ALERT"
        last = self.oracle_check_state_dir / "last.json"
        purge_failed = self.oracle_check_state_dir / ORACLE_PURGE_FAILED_FILE
        try:
            if purge_failed.exists():
                text = " ".join(
                    line.strip()
                    for line in purge_failed.read_text(encoding="utf-8", errors="replace").splitlines()
                    if line.strip()
                ) or "empty PURGE_FAILED file"
                return {name: False}, {
                    name: f"PURGE_FAILED {text} (the Oracle container could not be reached; the next purge "
                    "that gets through clears it)"[:600]
                }
            if alert.exists():
                reasons = [
                    line.strip()
                    for line in alert.read_text(encoding="utf-8", errors="replace").splitlines()
                    if line.strip()
                ]
                text = " | ".join(reasons) or "empty ALERT file"
                return {name: False}, {name: f"ALERT {text}"[:600]}
            if not last.is_file():
                return {name: False}, {name: f"no check result at {last} (check not installed or never ran)"}
            result = json.loads(last.read_text(encoding="utf-8"))
            measured_at = result["measured_at"]
            measured = datetime.fromisoformat(str(measured_at).replace("Z", "+00:00"))
            limit = self.oracle_check_max_age
            if limit is None:
                hours = result.get("check_period_hours", None)
                if hours is None:
                    period = ORACLE_CHECK_DEFAULT_PERIOD
                elif isinstance(hours, int) and not isinstance(hours, bool) and 1 <= hours <= 24:
                    period = timedelta(hours=hours)
                else:
                    raise ValueError(f"check_period_hours is not 1~24: {hours!r}")
                limit = oracle_check_max_age(period)
            age = self.clock.now() - measured
            if age > limit:
                return {name: False}, {
                    name: f"check result is stale: last successful check at {measured_at}, "
                    f"{int(age.total_seconds() // 3600)}h ago, limit "
                    f"{int(limit.total_seconds() // 3600)}h (the check failed "
                    "twice in a row or is not running; see /var/log/oracle-maintenance.log on tb-ops)"
                }
            return {name: True}, {}
        except Exception as error:
            return {name: False}, {name: f"unreadable check result: {type(error).__name__}: {error}"}

    def _archive_state_dirs(self) -> dict[str, Path]:
        """Check name -> facts folder for each VM testbed whose archive state is on (T, then S). The check covers
        the whole queue, not only that testbed's scenarios (S design §7-4: like the Oracle check, a recording
        holds 119 data of every domain)."""
        dirs = {ARCHIVE_STATE_CHECK_NAME: self.archive_state_dir, ARCHIVE_STATE_SMS_CHECK_NAME: self.sms_archive_state_dir}
        return {name: path for name, path in dirs.items() if path is not None}

    def _archive_state_facts(self, folder: Path | None = None) -> tuple[dict[str, Any] | None, bool, str]:
        """(facts, passes, detail) from <folder>/last.json (T's archive_state_dir by default); facts None when
        unreadable."""
        last = (folder or self.archive_state_dir) / "last.json"  # type: ignore[operator]
        if not last.is_file():
            return None, False, f"no db facts at {last} (periodic db read not installed or never ran)"
        try:
            facts = json.loads(last.read_text(encoding="utf-8"))
            passes, detail = archive_state_verdict(
                facts,
                self.clock.now(),
                max_facts_age=self.archive_state_max_facts_age,
            )
            return facts, passes, detail
        except Exception as error:
            return None, False, f"unreadable db facts: {type(error).__name__}: {error}"

    def _archive_state_readiness(self) -> tuple[dict[str, bool], dict[str, str]]:
        """Civil-petition archive state (ARCHIVE_STATE_* above). Never transient: a stalled
        archive needs a person. Checked with readiness and again right before each injection."""
        checks: dict[str, bool] = {}
        details: dict[str, str] = {}
        for name, folder in self._archive_state_dirs().items():
            _, passes, detail = self._archive_state_facts(folder)
            checks[name] = passes
            if not passes:
                details[name] = detail[:600]
        return checks, details

    def _write_archive_state(self, run_id: str) -> None:
        """Leave the facts and the verdict this injection started on in the run folder
        (runner execution record, not the recording) so the verify skill can judge them again. T's in
        archive_state.json as before, S's in archive_state_sms.json."""
        for name, folder in self._archive_state_dirs().items():
            filename = "archive_state.json" if name == ARCHIVE_STATE_CHECK_NAME else "archive_state_sms.json"
            self._write_archive_state_file(run_id, folder, filename)

    def _write_vm_pair_state(
        self, run_id: str, scenario_id: str | None, decoys: "list[DecoyRecord] | None" = None
    ) -> None:
        """pair.json for a run of a VM testbed (S design §7-4 "버전 표류와 쌍 조건"): whether T and S run the same
        software right now. A recording either way; pair false says it is not one of a pair, and why."""
        if self.vm_pair_state is None:
            return
        try:
            domain = self._scenario_domain(scenario_id)
        except ScenarioMetadataError:
            return
        if domain not in DOMAIN_REQUIRED_SIGNALS:
            return
        held = held_excuses(decoys or [])
        try:
            document = dict(self.vm_pair_state(excused=held) if held else self.vm_pair_state())
        except Exception as error:
            document = {"pair": False, "differences": [f"pair state unreadable: {type(error).__name__}: {error}"]}
        document["domain"] = domain
        path = self.runner.artifact_store.root / run_id / "pair.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(document, indent=2, sort_keys=True) + "\n", encoding="utf-8")

    def _write_archive_state_file(self, run_id: str, folder: Path, filename: str) -> None:
        facts, passes, detail = self._archive_state_facts(folder)
        document = {
            "checked_at": self._format(self.clock.now()),
            "facts": facts,
            "passes": passes,
            "detail": detail,
            # The rows limit this injection was judged against (cap + design daily writes x 2.5).
            "rows_limit": (facts or {}).get("rows_limit"),
            "missed_windows_limit": ARCHIVE_STATE_MISSED_WINDOWS_LIMIT,
            "archive_schedule": (facts or {}).get("archive_schedule"),
        }
        path = self.runner.artifact_store.root / run_id / filename
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(document, indent=2, sort_keys=True) + "\n", encoding="utf-8")

    @staticmethod
    def _readiness_failure_reason(
        readiness: OperationalReadiness, blockers: set[str]
    ) -> str:
        names = sorted(blockers)
        reason = f"operational readiness failed: {', '.join(names)}"
        why = "; ".join(
            f"{name}: {readiness.details[name]}"
            for name in names
            if name in readiness.details
        )
        return f"{reason} ({why})" if why else reason

    def _functional_readiness(self) -> dict[str, bool]:
        """Prove — not assume — the full pipeline before any scenario is spent.

        Root fix for the capture-time surprise lineage (inert preflight.json,
        missing QUERY_API_PASSWORD, 2026-07-21): every dependency any later
        stage needs is exercised live at queue start. Green results are cached
        for FUNCTIONAL_READINESS_TTL_SEC; any failure re-probes on next call.
        """
        if not self.functional_readiness_enabled:
            return {}
        now = self.clock.now()
        if self._functional_cache is not None:
            checked_at, cached = self._functional_cache
            fresh = (now - checked_at).total_seconds() < FUNCTIONAL_READINESS_TTL_SEC
            if fresh and all(cached.values()):
                return dict(cached)
        checks: dict[str, bool] = {}
        details: dict[str, str] = {}
        # A smoke pass exports nothing (capture_enabled gates the work itself),
        # so proving the capture chain would only let an unused dependency stop
        # the batch — which is what happened on 2026-08-04, twice over a busy
        # 119. The pass rule allows exactly this: drop what only exists to make
        # or keep cases, never anything that decides pass/fail.
        if capture_enabled():
            script = self.required_paths["capture_script"]
            try:
                result = subprocess.run(
                    [str(script), "--self-check"],
                    capture_output=True, text=True, timeout=120,
                )
                checks["capture_self_check"] = result.returncode == 0
                if result.returncode != 0:
                    details["capture_self_check"] = _tail(
                        result.stderr or result.stdout
                    )
            except Exception as error:
                checks["capture_self_check"] = False
                details["capture_self_check"] = f"{type(error).__name__}: {error}"
            passed, why = capture_contract_check(script)
            checks["capture_contract"] = passed
            if not passed:
                details["capture_contract"] = why
        try:
            from app.incident_close import open_incident_count

            open_incident_count()
            checks["lucida_incident_api"] = True
        except Exception as error:
            checks["lucida_incident_api"] = False
            details["lucida_incident_api"] = f"{type(error).__name__}: {error}"
        if self.preflight_probe is not None:
            try:
                observations = self.preflight_probe.collect(now=now)
                build_preflight_checks(observations)
                checks["preflight_signals"] = True
            except Exception as error:
                checks["preflight_signals"] = False
                details["preflight_signals"] = f"{type(error).__name__}: {error}"
        self._functional_cache = (now, dict(checks))
        self._functional_details = details
        return checks

    async def start(self, scenario_ids: list[str] | None = None) -> LiveQueueState:
        """Start the queue. ``scenario_ids`` narrows a cycle run to those approved
        scenarios for this queue only, like CYCLE_SCENARIOS but without a container
        restart: the operation harness starts one candidate at a time this way
        (testbed-services docs/spec-scenario-lifecycle.md)."""
        if scenario_ids is not None and not self.cycle_mode:
            raise RuntimeError("scenario_ids is only supported in cycle mode")
        if scenario_ids is not None and not scenario_ids:
            raise RuntimeError("scenario_ids must name at least one scenario")
        async with self._lock:
            current = self.snapshot()
            if current.phase in ACTIVE_PHASES:
                raise RuntimeError("live queue is already active")
            if current.phase == "paused":
                raise RuntimeError("live queue is paused; fix the blocker and use resume")
            readiness = await asyncio.to_thread(self.readiness)
            if not readiness.ready:
                raise RuntimeError(f"live queue readiness failed: {', '.join(readiness.missing)}")
            now_at = self.clock.now()
            now = self._format(now_at)
            if self.cycle_mode:
                scenario_ids, snapshot_sha256 = self._cycle_contract(
                    tuple(scenario_ids) if scenario_ids is not None else None
                )
                # A new queue after a cancel (testbed-operate holds a scenario
                # with cancel, then starts the next) must not open its normal
                # window inside the tail of the last run either (review R2).
                settle_until = await asyncio.to_thread(self._recent_settle_not_before, now_at)
                reset_at = (
                    self._format(max(now_at, settle_until)) if settle_until is not None else now
                )
                state = LiveQueueState(
                    queue_id=f"cycle-{len(scenario_ids)}-{uuid.uuid4().hex[:8]}",
                    scenario_ids=scenario_ids,
                    catalog_snapshot_sha256=snapshot_sha256,
                    cycle_mode=True,
                    phase="cycle_reset",
                    phase_started_at=now,
                    expected_transition_at=reset_at,
                    reason=(
                        f"started; normal window held until {reset_at}"
                        if reset_at != now
                        else None
                    ),
                    started_at=now,
                    updated_at=now,
                )
            else:
                scenario_ids, snapshot_sha256 = self._queue_contract()
                state = LiveQueueState(
                    queue_id=f"live-{len(scenario_ids)}-{uuid.uuid4().hex[:8]}",
                    scenario_ids=scenario_ids,
                    catalog_snapshot_sha256=snapshot_sha256,
                    phase="running",
                    started_at=now,
                    updated_at=now,
                )
            self._write(state)
        self.ensure_worker()
        return self.snapshot()

    async def resume(self) -> LiveQueueState:
        async with self._lock:
            state = self.snapshot()
            if state.phase != "paused":
                raise RuntimeError("only a paused live queue can be resumed")
            readiness = await asyncio.to_thread(self.readiness)
            if not readiness.ready:
                raise RuntimeError(f"live queue readiness failed: {', '.join(readiness.missing)}")
            if state.cycle_mode:
                # A run whose injection succeeded and only its capture failed is
                # captured again, nothing else (spec §2.2 resume table: capture ->
                # retry capture only), while 119 still holds its window.
                retry_refused: str | None = None
                retry = await asyncio.to_thread(self._capture_retry_check, state)
                if retry is not None:
                    allowed, detail = retry
                    logger.warning("live queue %s: %s", state.queue_id, detail)
                    if allowed:
                        # The pause thawed the trainer; hold it again so the
                        # retried capture does not race further training.
                        await asyncio.to_thread(self._freeze_trainer)
                        try:
                            state = await asyncio.to_thread(self._rearm_capture, state, detail)
                        except Exception:
                            await asyncio.to_thread(self._thaw_trainer)
                            raise
                        self._write(state)
                        self.runner.ensure_capture_worker()
                        self.ensure_worker()
                        return self.snapshot()
                    retry_refused = detail
                # Otherwise re-enter at the safe point: restart the current
                # scenario's cycle from trainer_reset. Timed phases resume on
                # their own (expected_transition_at persists), so only the paused
                # case reaches here.
                now_at = self.clock.now()
                now = self._format(now_at)
                # The paused run (a DIRTY one cleaned up by hand, typically)
                # gets the same settle a restart gives before the next normal
                # window. F63-R on 2026-10-26: cleanup ended 06:44:09, resume
                # at 06:49:28 started the baseline 15 minutes inside its tail.
                # Also every other recently active run: a pause that landed while
                # a restart was already holding cycle_reset has no current run
                # left, but its settle still stands (review R2).
                settle_candidates = [
                    value
                    for value in (
                        self._settle_not_before(state.current_run_id, now_at),
                        await asyncio.to_thread(self._recent_settle_not_before, now_at),
                    )
                    if value is not None
                ]
                settle_until = max(settle_candidates) if settle_candidates else None
                reset_at = (
                    self._format(max(now_at, settle_until)) if settle_until is not None else now
                )
                state = state.model_copy(
                    update={
                        "phase": "cycle_reset",
                        "current_scenario_id": None,
                        "current_run_id": None,
                        "cycle_started_at": None,
                        "cycle_buffer_started_at": None,
                        "cycle_golden_id": None,
                        "cycle_golden_sha256": None,
                        "cycle_golden_stream": None,
                        "cycle_seasonal_window": None,
                        # Operator resume clears the restart budget: a fixed blocker
                        # shouldn't leave a stale count that pauses again immediately.
                        "cycle_restart_counts": {},
                        "pending_retry_capture_run_id": None,
                        "phase_started_at": now,
                        "expected_transition_at": reset_at,
                        "reason": "; ".join(
                            part
                            for part in (
                                retry_refused,
                                f"resumed; normal window held until {reset_at}"
                                if reset_at != now
                                else None,
                            )
                            if part
                        )
                        or None,
                        "updated_at": now,
                    }
                )
                self._write(state)
                self.ensure_worker()
                return self.snapshot()
            current_run_id = state.current_run_id
            capture_job = self._capture_job(current_run_id) if current_run_id else None
            previous_t2 = self._previous_t2(current_run_id)
            update = {
                "phase": "running",
                "current_scenario_id": None,
                "current_run_id": None,
                "clean_window_not_before": None,
                "reason": None,
                "updated_at": self._format(self.clock.now()),
            }
            scenario_ids, snapshot_sha256 = self._queue_contract()
            if scenario_ids != state.scenario_ids:
                raise RuntimeError("live queue repair cannot change the frozen scenario list")
            update["catalog_snapshot_sha256"] = snapshot_sha256
            capture_can_resume = (
                capture_job is not None
                and capture_job.status in {"pending", "model_requested", "completed"}
                and current_run_id is not None
                and self._controller_evidence_error(current_run_id) is None
            )
            if capture_can_resume:
                update.update(
                    {
                        "phase": "waiting_capture",
                        "current_scenario_id": state.current_scenario_id,
                        "current_run_id": current_run_id,
                    }
                )
            elif previous_t2 is not None:
                resume_window = inter_scenario_gap()
                if state.current_scenario_id and current_run_id:
                    resume_window = self._retry_clean_window(
                        state.current_scenario_id, current_run_id
                    )
                update.update(
                    {
                        "phase": "waiting_clean_window",
                        "clean_window_not_before": self._format(previous_t2 + resume_window),
                    }
                )
            state = state.model_copy(update=update)
            self._write(state)
        if state.phase == "waiting_capture":
            self.runner.ensure_capture_worker()
        self.ensure_worker()
        return self.snapshot()

    async def cancel(self, reason: str | None = None) -> LiveQueueState:
        """Close a paused queue without re-running its current scenario.

        ``resume`` always re-enters the paused scenario, so a queue whose only
        scenario was put on hold could never move on: ``start`` refuses while
        paused. Cancel ends it as ``completed`` (keeping the pause reason) so the
        operator can ``start`` the next candidate. It does not touch run
        evidence or a DIRTY coordinator; ``start`` still requires readiness.
        """
        async with self._lock:
            state = self.snapshot()
            if state.phase != "paused":
                raise RuntimeError("only a paused live queue can be cancelled")
            previous = state.reason or "no pause reason"
            # A VM decoy that may still hold its change is put back first; one that cannot be put back keeps the
            # queue paused with its record, so nothing starts on top of it (review rv-t4u4 M1).
            state, failed = await asyncio.to_thread(self._revert_held_decoys, state, "on cancel")
            if failed is not None:
                self._write(state.model_copy(update={"reason": f"{failed} (paused: {previous})"}))
                raise RuntimeError(f"cancel refused: {failed}")
            state = await asyncio.to_thread(self._complete, state)
            note = f"cancelled by operator: {reason}" if reason else "cancelled by operator"
            state = state.model_copy(update={"reason": f"{note} (paused: {previous})"})
            self._write(state)
        return self.snapshot()

    async def append_promoted(self) -> LiveQueueState:
        """Append newly approved live scenarios without changing queued work."""
        async with self._lock:
            state = self.snapshot()
            if state.queue_id is None or state.phase == "completed":
                raise RuntimeError("an active live queue is required")
            scenario_ids, snapshot_sha256 = self._queue_contract()
            if scenario_ids[: len(state.scenario_ids)] != state.scenario_ids:
                raise RuntimeError("promoted scenarios must append to the frozen queue")
            state = state.model_copy(
                update={
                    "scenario_ids": scenario_ids,
                    "catalog_snapshot_sha256": snapshot_sha256,
                    "updated_at": self._format(self.clock.now()),
                }
            )
            self._write(state)
        self.ensure_worker()
        return self.snapshot()

    async def tick(self) -> LiveQueueState:
        async with self._lock:
            self._event_loop = asyncio.get_running_loop()
            state = self.snapshot()
            if state.phase in {"idle", "paused", "completed"}:
                return state
            if self.runner.coordinator.snapshot().dirty_run is not None:
                return await asyncio.to_thread(
                    self._pause, state, "DIRTY coordinator state blocks the live queue"
                )
            if state.cycle_mode:
                return await self._tick_cycle(state)
            state = await asyncio.to_thread(self._append_promoted_if_available, state)
            if state.phase == "running":
                return await self._tick_running(state)
            if state.phase == "waiting_capture":
                return await asyncio.to_thread(self._tick_capture, state)
            # The clean-window tick re-probes operational readiness, which
            # shells out to the capture self-check (up to 120s). Both sync
            # ticks are file/subprocess work with no event-loop resources, so
            # they run on a thread — served inline they starved the coordinator
            # heartbeat until an active lease expired (#31, 2026-08-03 batch).
            return await asyncio.to_thread(self._tick_clean_window, state)

    def _append_promoted_if_available(self, state: LiveQueueState) -> LiveQueueState:
        """Discover valid append-only promotions without operator intervention.

        Registry/manifests may be updated non-atomically during deployment, so an
        incomplete snapshot is retried on the next poll rather than pausing an
        otherwise healthy live run.
        """
        try:
            scenario_ids, snapshot_sha256 = self._queue_contract()
        except Exception:
            return state
        if scenario_ids[: len(state.scenario_ids)] != state.scenario_ids:
            return state
        if len(scenario_ids) == len(state.scenario_ids):
            return state
        state = state.model_copy(
            update={
                "scenario_ids": scenario_ids,
                "catalog_snapshot_sha256": snapshot_sha256,
                "updated_at": self._format(self.clock.now()),
            }
        )
        self._write(state)
        return state

    async def _tick_running(self, state: LiveQueueState) -> LiveQueueState:
        """v2 running tick. The gate before the start (protection window, R6
        preflight probe, golden restore over ssh) and the evidence reads after
        it are blocking, so they run on worker threads; only runner.start runs
        on the loop."""
        if state.current_run_id is not None:
            current = self.runner.get_current()
            return await asyncio.to_thread(self._tick_running_watch, state, current)
        self.injection_reserved = True
        try:
            early, scenario_id, verdict = await asyncio.to_thread(
                self._prepare_v2_injection, state
            )
            if early is not None:
                return early
            # The clean-window / scenario_overlap gates enforce capture-window
            # separation, so a pass that captures nothing has nothing for them
            # to protect. The preflight gate above still ran, and it measures
            # cleanliness rather than assuming a gap.
            run = await self.runner.start(
                scenario_id=scenario_id,
                mode="run",
                skip_isolation_checks=not isolation_checks_enabled(),
            )
        except Exception as error:
            return await asyncio.to_thread(
                self._pause, state, f"start failed for {scenario_id}: {error}"
            )
        finally:
            self.injection_reserved = False
        return await asyncio.to_thread(
            self._enter_v2_running, state, scenario_id, run, verdict
        )

    def _prepare_v2_injection(
        self, state: LiveQueueState
    ) -> tuple[LiveQueueState | None, str | None, PreflightVerdict | None]:
        if state.next_index >= len(state.scenario_ids):
            return self._complete(state), None, None
        if self._runner_engaged():
            return state, None, None
        scenario_id = state.scenario_ids[state.next_index]
        # Daily normal-segment protection: never let an injection start
        # inside — or bleed into — the 00:00-02:00 KST clean window.
        deferral = self._protection_window_reason(self.clock.now())
        if deferral is not None:
            if state.reason == deferral:
                return state, None, None
            deferred = state.model_copy(
                update={"reason": deferral, "updated_at": self._format(self.clock.now())}
            )
            self._write(deferred)
            return deferred, None, None
        # Every domain app pod Ready before this injection (v4 ORAFIX); the previous scenario's
        # cleanup and recovery are done by now, so a pod down here is a broken testbed.
        metadata = self._scenario_metadata_blocker(scenario_id)
        if metadata is not None:
            return self._pause(state, metadata), None, None
        verdict_pods, detail = self._domain_pods_gate(scenario_id)
        if verdict_pods == "hold":
            return state, None, None
        if verdict_pods == "pause":
            return self._pause(state, detail or DOMAIN_PODS_CHECK_NAME), None, None
        if self._monitoring_load_gate()[0]:
            return state, None, None
        vm_state = self._vm_domain_state_blocker(scenario_id)
        if vm_state is not None:
            return self._pause(state, vm_state), None, None
        # R6 preflight gate: prove [t1-10m, t1] is clean before injecting.
        short_circuit, verdict = self._preflight_gate(state, scenario_id)
        if short_circuit is not None:
            return short_circuit, None, None
        try:
            self._restore_golden(scenario_id)
        except Exception as error:
            return (
                self._pause(state, f"golden restore failed for {scenario_id}: {error}"),
                None,
                None,
            )
        return None, scenario_id, verdict

    def _enter_v2_running(
        self, state: LiveQueueState, scenario_id: str, run, verdict: PreflightVerdict | None
    ) -> LiveQueueState:
        if verdict is not None:
            self._write_preflight(run.run_id, verdict)
        self._write_archive_state(run.run_id)
        self._write_vm_pair_state(run.run_id, scenario_id)
        self._write_normal_segment_marker(run.run_id)
        self._write_batch_marker(run.run_id, state)
        state = state.model_copy(
            update={
                "current_scenario_id": scenario_id,
                "current_run_id": run.run_id,
                "preflight_attempts": 0,
                "preflight_retry_not_before": None,
                "reason": None,
                "updated_at": self._format(self.clock.now()),
            }
        )
        self._write(state)
        return state

    def _tick_running_watch(self, state: LiveQueueState, current) -> LiveQueueState:
        if current is not None and current.run_id == state.current_run_id:
            if current.status in {"running", "cleanup_running"}:
                return state
            if current.dirty:
                return self._pause(state, f"DIRTY run: {current.run_id}")
            if current.status != "succeeded":
                return self._pause(state, f"scenario evidence failed: {current.run_id}")
        elif self.runner.coordinator.snapshot().active_lease is not None:
            return state

        evidence_error = self._controller_evidence_error(state.current_run_id)
        if evidence_error is not None:
            retry_reason = self._controller_retry_reason(state.current_run_id)
            retries = state.auto_retry_counts.get(state.current_scenario_id or "", 0)
            previous_t2 = self._previous_t2(state.current_run_id)
            if (
                retry_reason is not None
                and (
                    retry_reason in TRANSIENT_AUTO_RETRY_REASONS
                    or retry_reason.startswith(TRANSIENT_AUTO_RETRY_PREFIXES)
                )
                and state.current_scenario_id is not None
                and retries < MAX_TRANSIENT_AUTO_RETRIES
                and previous_t2 is not None
            ):
                counts = dict(state.auto_retry_counts)
                counts[state.current_scenario_id] = retries + 1
                retry_window = self._retry_clean_window(
                    state.current_scenario_id, state.current_run_id
                )
                state = state.model_copy(
                    update={
                        "phase": "waiting_clean_window",
                        "current_scenario_id": None,
                        "current_run_id": None,
                        "clean_window_not_before": self._format(
                            previous_t2 + retry_window
                        ),
                        "auto_retry_counts": counts,
                        "pending_retry_capture_run_id": None,
                        "last_auto_retry_reason": retry_reason,
                        "reason": None,
                        "updated_at": self._format(self.clock.now()),
                    }
                )
                self._write(state)
                return state
            return self._pause(state, evidence_error)
        job = self._capture_job(state.current_run_id)
        if job is None and capture_enabled():
            return self._pause(state, f"capture was not scheduled: {state.current_run_id}")
        state = state.model_copy(
            update={"phase": "waiting_capture", "updated_at": self._format(self.clock.now())}
        )
        self._write(state)
        return state

    def _tick_capture(self, state: LiveQueueState) -> LiveQueueState:
        assert state.current_run_id is not None
        # With capture off there is no export to wait on or to prove: the run's
        # own evidence, already checked above, is the whole result of the pass.
        if capture_enabled():
            job = self._capture_job(state.current_run_id)
            if job is None:
                return self._pause(state, f"capture job disappeared: {state.current_run_id}")
            if job.status == "failed":
                return self._pause(state, f"capture failed: {state.current_run_id}: {job.failure}")
            if job.status != "completed":
                return state
            if not (self.runner.artifact_store.root / state.current_run_id / "capture-complete.json").is_file():
                return self._pause(state, f"capture completion evidence missing: {state.current_run_id}")
        self._thaw_trainer()
        completed = [*state.completed_run_ids, state.current_run_id]
        next_index = state.next_index + 1
        first_gate = state.first_gate_passed or state.next_index == 0
        if next_index >= len(state.scenario_ids):
            return self._complete(
                state.model_copy(
                    update={
                        "completed_run_ids": completed,
                        "next_index": next_index,
                        "first_gate_passed": first_gate,
                    }
                )
            )
        # The gap to the next scenario is measured from this run's t2. Read it
        # through _previous_t2, which falls back to the run's own state.json —
        # with capture off there is no job to carry it. Fail safe if neither is
        # readable: measuring from now is never shorter than measuring from t2.
        t2 = self._previous_t2(state.current_run_id) or self.clock.now()
        state = state.model_copy(
            update={
                "phase": "waiting_clean_window",
                "next_index": next_index,
                "completed_run_ids": completed,
                "first_gate_passed": first_gate,
                "current_scenario_id": None,
                "current_run_id": None,
                "clean_window_not_before": self._format(t2 + inter_scenario_gap()),
                "updated_at": self._format(self.clock.now()),
            }
        )
        self._write(state)
        return state

    def _tick_clean_window(self, state: LiveQueueState) -> LiveQueueState:
        if state.clean_window_not_before is None:
            return self._pause(state, "clean-window deadline is missing")
        if self.clock.now().astimezone(timezone.utc) < parse_utc(
            state.clean_window_not_before, field="clean_window_not_before"
        ):
            return state
        readiness = self.readiness()
        if not readiness.ready:
            blockers = set(readiness.missing) - {"coordinator_clean", "runner_idle"}
            if blockers:
                now = self.clock.now()
                if blockers <= TRANSIENT_READINESS_CHECKS:
                    if self._probe_grace_since is None:
                        self._probe_grace_since = now
                    if now - self._probe_grace_since < READINESS_PROBE_GRACE:
                        return state
                return self._pause(
                    state, self._readiness_failure_reason(readiness, blockers)
                )
            return state
        self._probe_grace_since = None
        state = state.model_copy(
            update={
                "phase": "running",
                "clean_window_not_before": None,
                "pending_retry_capture_run_id": None,
                "updated_at": self._format(self.clock.now()),
            }
        )
        self._write(state)
        return state

    # ------------------------------------------------------------------
    # v3 continuous-cycle state machine (CYCLE_MODE only)
    # ------------------------------------------------------------------
    async def _tick_cycle(self, state: LiveQueueState) -> LiveQueueState:
        """Dispatch one cycle tick.

        Every phase does blocking work: ssh golden restore and trainer
        freeze/thaw (up to 900s), the R6 preflight probe and incident sweep
        against 119, run artifact reads. Done inline they froze the event loop
        that serves the API and runs the watchdog, which is how the runner went
        unresponsive for minutes after a cycle restart (2026-10-12, 10-22) and
        how a watchdog reclaimed a live run's lease (2026-10-26). So each phase
        runs on a worker thread. Two stay here and push their own blocking
        steps to threads: the buffer, whose injection start belongs to the
        runner's loop, and the normal window, whose decoy steps are async.
        """
        if state.phase == "cycle_normal":
            return await self._tick_cycle_normal(state)
        if state.phase == "cycle_buffer":
            return await self._tick_cycle_buffer(state)
        if state.phase == "running":
            current = self.runner.get_current()
            return await asyncio.to_thread(self._tick_cycle_running, state, current)
        handler = {
            "cycle_reset": self._tick_cycle_reset,
            "cycle_cooldown": self._tick_cycle_cooldown,
            "waiting_capture": self._tick_cycle_capture,
        }.get(state.phase)
        if handler is None:
            return await asyncio.to_thread(
                self._pause, state, f"unknown cycle phase: {state.phase}"
            )
        if state.phase != "cycle_reset":
            return await asyncio.to_thread(handler, state)
        # The golden restore rewrites AI state; no manual injection meanwhile.
        self.injection_reserved = True
        try:
            return await asyncio.to_thread(handler, state)
        finally:
            self.injection_reserved = False

    def _tick_cycle_reset(self, state: LiveQueueState) -> LiveQueueState:
        """Start a cycle: restore golden, then resume trainer for the 2h lead-in.

        Golden restore itself freezes the trainer (docker stop); we thaw straight
        after so the trainer learns on the clean normal-only window (spec §2.2 /
        spec-trainer-reset §5). Restore already retries once internally, so a
        raised failure is terminal -> pause (resume table: reset failure).
        """
        if state.next_index >= len(state.scenario_ids):
            return self._complete(state)
        if self._runner_engaged():
            return state
        # A resume re-enters here with the paused cycle's records: a VM decoy that may still hold its change is put
        # back before the new plan drops them (review rv-t4u4 M1). One that cannot be put back stops the queue.
        state, failed = self._revert_held_decoys(state, "before the next cycle")
        if failed is not None:
            return self._pause(state, failed)
        # A restart or resume schedules this phase for after the previous
        # run's effect has ended and cooled down (see _settle_not_before); the
        # 2h normal window must not begin before then.
        if not self._transition_due(state):
            return state
        scenario_id = state.scenario_ids[state.next_index]
        # The earliest this cycle can inject; a start window pause or hold here costs nothing, a restore and a lead-in do.
        now = self.clock.now()
        window, window_reason, hold = self._start_window_gate(
            scenario_id, now + CYCLE_NORMAL_DURATION + CYCLE_BUFFER_DURATION, "earliest injection", may_wait=True
        )
        if window == "pause":
            return self._pause(state, window_reason or "start cap")
        if window == "wait" and hold is not None:
            held = state.model_copy(
                update={
                    "expected_transition_at": self._format(now + hold + timedelta(seconds=1)),
                    "reason": window_reason,
                    "updated_at": self._format(now),
                }
            )
            self._write(held)
            return held
        try:
            golden = self._restore_golden(scenario_id)
        except Exception as error:
            return self._pause(state, f"golden reset failed for {scenario_id}: {error}")
        self._thaw_trainer()
        now = self.clock.now()
        golden_stream, seasonal = self._cycle_restore_records(golden, now)
        try:
            decoy_seed, decoy_policy_sha256, decoys = self._plan_cycle_decoys(
                state, scenario_id, now
            )
        except Exception as error:
            return self._pause(state, f"decoy plan failed for {scenario_id}: {error}")
        state = state.model_copy(
            update={
                "phase": "cycle_normal",
                "current_scenario_id": scenario_id,
                "current_run_id": None,
                "cycle_started_at": self._format(now),
                "cycle_buffer_started_at": None,
                "phase_started_at": self._format(now),
                "expected_transition_at": self._format(now + CYCLE_NORMAL_DURATION),
                "cycle_golden_id": (golden or {}).get("id"),
                "cycle_golden_sha256": (golden or {}).get("sha256"),
                "cycle_golden_stream": golden_stream,
                "cycle_seasonal_window": seasonal,
                "cycle_decoy_seed": decoy_seed,
                "cycle_decoy_policy_sha256": decoy_policy_sha256,
                "cycle_decoys": decoys,
                # Keep why the previous attempt was restarted visible for the
                # whole normal window. Clearing it here is how the 2026-10-22
                # F35-P restart reason vanished before anyone read it.
                "reason": state.reason,
                "updated_at": self._format(now),
            }
        )
        self._write(state)
        # Begin periodic topology capture for the whole cycle (normal .. capture).
        self._start_cycle_topology(state)
        return state

    async def _tick_cycle_normal(self, state: LiveQueueState) -> LiveQueueState:
        """Hold the 2h lead-in. Baseline load is supplied out-of-band by the
        tb-runner systemd loadgen; the queue health-checks and runs the cycle's
        planned decoy deployments (U7). Any health failure restarts the whole
        cycle (resume table: normal).

        Runs on the loop because the decoy steps are async; each blocking step
        (health probe, restart, trainer freeze over ssh) goes to a thread."""
        health_error = await asyncio.to_thread(self._cycle_health_error)
        if health_error is not None:
            return await asyncio.to_thread(
                self._restart_cycle, state, f"normal-phase health failed: {health_error}"
            )
        state = await self._advance_decoys(state)
        if not self._transition_due(state):
            return state
        state = await self._settle_decoys_at_buffer(state)
        return await asyncio.to_thread(self._enter_cycle_buffer, state)

    def _enter_cycle_buffer(self, state: LiveQueueState) -> LiveQueueState:
        """Freeze the trainer at buffer start (=t1-10m) and open the 10m gate."""
        try:
            self._freeze_trainer()
        except Exception as error:
            return self._pause(state, f"trainer freeze failed at buffer: {error}")
        now = self.clock.now()
        state = state.model_copy(
            update={
                "phase": "cycle_buffer",
                "cycle_buffer_started_at": self._format(now),
                "phase_started_at": self._format(now),
                "expected_transition_at": self._format(now + CYCLE_BUFFER_DURATION),
                "preflight_attempts": 0,
                "preflight_retry_not_before": None,
                "reason": None,
                "updated_at": self._format(now),
            }
        )
        self._write(state)
        return state

    async def _tick_cycle_buffer(self, state: LiveQueueState) -> LiveQueueState:
        """Hold the 10m buffer, then run the R6 preflight gate over that same
        window and inject. A dirty buffer restarts the cycle rather than skipping
        (resume table: buffer -> cleanup-guaranteed cycle restart).

        The gate (preflight probe, incident sweep) runs on a worker thread and
        the bookkeeping after the start does too; runner.start stays on the
        loop because it creates the run's task there."""
        if self._runner_engaged():
            return state
        if not self._transition_due(state):
            return state
        scenario_id = state.scenario_ids[state.next_index]
        self.injection_reserved = True
        try:
            unsettled = await self._unsettled_decoy(state)
            if unsettled is not None:
                return await asyncio.to_thread(self._restart_cycle, state, unsettled)
            short = self._held_guard_blocker(state, scenario_id)
            if short is not None:
                return await asyncio.to_thread(self._restart_cycle, state, short)
            early, verdict = await asyncio.to_thread(self._cycle_buffer_gate, state, scenario_id)
            if early is not None:
                return early
            try:
                # The cycle time axis provides injection separation, so opt out of the
                # v2 clean-window / scenario_overlap eligibility gates (root fix for the
                # abandoned-run overlap that the exemption marker only patched).
                run = await self.runner.start(
                    scenario_id=scenario_id, mode="run", skip_isolation_checks=True
                )
            except Exception as error:
                return await asyncio.to_thread(
                    self._restart_cycle,
                    state,
                    f"injection start failed for {scenario_id}: {error}",
                )
        finally:
            self.injection_reserved = False
        return await asyncio.to_thread(self._enter_cycle_running, state, run, verdict)

    def _monitoring_load_gate(self) -> tuple[bool, str | None]:
        """(hold, detail) for 119's load right before an injection (MONITORING_LOAD_* above). Looks again at most every
        MONITORING_LOAD_RECHECK; the reading the injection started on is kept for its preflight record."""
        if self.monitoring_load_probe is None:
            return False, None
        now = self.clock.now()
        if self._monitoring_looked is None or now - self._monitoring_looked >= MONITORING_LOAD_RECHECK:
            self._monitoring_looked = now
            try:
                self._monitoring_reading = dict(self.monitoring_load_probe())
            except Exception as error:
                self._monitoring_reading = {"error": f"{type(error).__name__}: {error}"[:300]}
        reading = self._monitoring_reading or {}
        if "error" in reading:
            detail = f"119 load unreadable: {reading['error']}"
        else:
            cpu, load = float(reading["cpu_busy_pct"]), float(reading["load1_min"])
            steal = float(reading["steal_pct"])
            if (cpu < self.monitoring_cpu_max_pct and load < self.monitoring_load1_max
                    and steal < self.monitoring_steal_max_pct):
                return False, None
            detail = (f"119 CPU user+system {cpu:.1f}% (limit {self.monitoring_cpu_max_pct:g}), load1 lowest "
                      f"{load:.1f} (limit {self.monitoring_load1_max:g}), steal {steal:.1f}% "
                      f"(limit {self.monitoring_steal_max_pct:g}) over the last 10 minutes")
        logger.warning("injection held: %s: %s", MONITORING_LOAD_CHECK_NAME, detail)
        return True, detail

    def _domain_pods_gate(self, scenario_id: str | None = None) -> tuple[str, str | None]:
        """("go", None), ("hold", detail) or ("pause", reason) for the testbed app pods right before an
        injection (DOMAIN_PODS_* above). Hold keeps the queue in its phase; the next tick asks again.
        Every domain, the VM testbed included (command-session decision on review rv-t4r3 M3): a recording holds
        all of 119 whatever its domain, the same reason the archive state gates the whole queue (11-17)."""
        del scenario_id
        if self.domain_pods_probe is None:
            return "go", None
        now = self.clock.now()
        if self._domain_pods_looked is not None and now - self._domain_pods_looked > DOMAIN_PODS_HOLD_GAP:
            # Not an unbroken wait: forget it before looking again.
            self._domain_pods_since = self._domain_pods_looked = self._domain_pods_detail = None
        if (
            self._domain_pods_since is not None
            and self._domain_pods_looked is not None
            and now - self._domain_pods_looked < DOMAIN_PODS_RECHECK
        ):
            return "hold", self._domain_pods_detail
        try:
            detail = self.domain_pods_probe()
        except Exception as error:
            detail = f"probe failed: {type(error).__name__}: {error}"
        if detail is None:
            self._domain_pods_since = self._domain_pods_looked = self._domain_pods_detail = None
            return "go", None
        detail = str(detail)[:600]
        if self._domain_pods_since is None:
            self._domain_pods_since = now
        self._domain_pods_looked = now
        self._domain_pods_detail = detail
        held = now - self._domain_pods_since
        if held < DOMAIN_PODS_GRACE:
            logger.warning("injection held %ds: %s: %s", int(held.total_seconds()), DOMAIN_PODS_CHECK_NAME, detail)
            return "hold", detail
        self._domain_pods_since = self._domain_pods_looked = self._domain_pods_detail = None
        return "pause", (
            f"operational readiness failed: {DOMAIN_PODS_CHECK_NAME} ({DOMAIN_PODS_CHECK_NAME}: {detail}; "
            f"not Ready for {int(held.total_seconds())}s, limit {int(DOMAIN_PODS_GRACE.total_seconds())}s)"
        )

    def _scenario_domain(self, scenario_id: str | None) -> str | None:
        """The scenario's domain from the scenario metadata, None when its entry names none (older entries).

        Closed when it cannot be known (review rv-t4r3 M2): an unreadable registry or a scenario without an entry
        raises ScenarioMetadataError instead of answering None, which would judge a VM testbed scenario on the R6
        signals with no drift gate. None for no scenario at all (readiness)."""
        if not scenario_id:
            return None
        try:
            registry = json.loads(self.runner.scenario_metadata_path.read_text(encoding="utf-8"))
            entry = (registry.get("scenarios") or {}).get(scenario_id)
        except Exception as error:
            raise ScenarioMetadataError(
                f"scenario metadata unreadable at {self.runner.scenario_metadata_path}: {type(error).__name__}: {error}"
            ) from None
        if not isinstance(entry, dict):
            raise ScenarioMetadataError(f"scenario metadata has no entry for {scenario_id}")
        domain = entry.get("domain")
        if domain is not None and not isinstance(domain, str):
            raise ScenarioMetadataError(f"scenario metadata domain of {scenario_id} is not a string: {domain!r}")
        return domain

    def _scenario_metadata_blocker(self, scenario_id: str) -> str | None:
        """Pause reason when the scenario's domain cannot be known right before its injection (M2)."""
        try:
            self._scenario_domain(scenario_id)
        except ScenarioMetadataError as error:
            logger.warning("injection refused: %s", error)
            return f"operational readiness failed: {SCENARIO_METADATA_CHECK_NAME} ({SCENARIO_METADATA_CHECK_NAME}: {error})"
        return None

    def _vm_domain_state_blocker(
        self, scenario_id: str | None, decoys: "list[DecoyRecord] | None" = None
    ) -> str | None:
        """Pause reason when a VM testbed scenario would start on drifted VMs (VM_DOMAIN_STATE_CHECK_NAME). The files
        a held VM decoy of the cycle changed are excused on its node (D1 (b), decoys.held_excuses)."""
        metadata = self._scenario_metadata_blocker(scenario_id) if scenario_id else None
        if metadata is not None:
            return metadata
        domain = self._scenario_domain(scenario_id)
        if domain not in DOMAIN_REQUIRED_SIGNALS:
            return None
        gate = self.vm_domain_states.get(domain) or (self.vm_domain_state if domain == VM_DOMAIN else None)
        if gate is None:
            return None
        held = held_excuses(decoys or [])
        try:
            detail = gate(excused=held) if held else gate()
        except Exception as error:
            detail = f"state unreadable: {type(error).__name__}: {error}"
        if detail is None:
            return None
        detail = str(detail)[:600]
        logger.warning("injection refused: %s: %s", VM_DOMAIN_STATE_CHECK_NAME, detail)
        return f"operational readiness failed: {VM_DOMAIN_STATE_CHECK_NAME} ({VM_DOMAIN_STATE_CHECK_NAME}: {detail})"

    def _preflight_probe_for(self, scenario_id: str | None) -> "tuple[PreflightProbe | None, str | None]":
        """(probe, domain whose signal set it fills) for the scenario about to inject."""
        domain = self._scenario_domain(scenario_id)
        if domain in self.domain_preflight_probes:
            return self.domain_preflight_probes[domain], domain
        if domain in DOMAIN_REQUIRED_SIGNALS:
            return None, domain
        return self.preflight_probe, None

    def _preflight_applies(self, scenario_id: str | None) -> bool:
        try:
            probe, domain = self._preflight_probe_for(scenario_id)
        except ScenarioMetadataError:
            return True  # the gate runs and its probe call fails with the reason (closed)
        # A domain with its own signal set always goes through the gate: without its probe the gate fails.
        return probe is not None or domain in DOMAIN_REQUIRED_SIGNALS

    def _oracle_check_blocker(self) -> str | None:
        """Pause reason when the banking Oracle check blocks, read right before a cycle injection.

        The cycle queue does not run readiness() between scenarios (review rv-orafix M1), so the
        buffer gate reads the same signals readiness() reads at a v2 injection start: PURGE_FAILED,
        ALERT, and a missing, stale or unreadable last.json (_oracle_check_readiness). Same state,
        same decision in both modes (command session decision, ORAFIX round 3). None of these is
        transient: PURGE_FAILED already needs two failed attempts and the rest need a person."""
        checks, details = self._oracle_check_readiness()
        if not checks or checks.get(ORACLE_CHECK_NAME, True):
            return None
        detail = details.get(ORACLE_CHECK_NAME, "")
        return f"operational readiness failed: {ORACLE_CHECK_NAME} ({ORACLE_CHECK_NAME}: {detail})"

    def _cycle_buffer_gate(
        self, state: LiveQueueState, scenario_id: str
    ) -> tuple[LiveQueueState | None, PreflightVerdict | None]:
        verdict = None
        window, window_reason, _ = self._start_window_gate(scenario_id, self.clock.now(), "injection")
        if window != "go":
            return self._pause(state, window_reason or "start cap"), None
        # The cycle queue does not re-run readiness between scenarios; the archive state is
        # checked here so no injection starts on a drifting baseline (needs a person: pause).
        archive_checks, archive_details = self._archive_state_readiness()
        failed_archive = [name for name, passes in archive_checks.items() if not passes]
        if failed_archive:
            # Each failed check by its own name and its own words (review rv-st4r M1: an S-only failure used to be
            # reported as T's check with an empty detail).
            return (
                self._pause(
                    state,
                    f"operational readiness failed: {', '.join(failed_archive)} ("
                    + "; ".join(f"{name}: {archive_details.get(name, '')}" for name in failed_archive)
                    + ")",
                ),
                None,
            )
        oracle = self._oracle_check_blocker()
        if oracle is not None:
            return self._pause(state, oracle), None
        # A domain app pod that is not Ready at injection start is a broken testbed, not a scenario
        # effect (none runs yet). Held for the grace first; past it, a person is needed: pause.
        metadata = self._scenario_metadata_blocker(scenario_id)
        if metadata is not None:
            return self._pause(state, metadata), None
        verdict_pods, detail = self._domain_pods_gate(scenario_id)
        if verdict_pods == "hold":
            return state, None
        if verdict_pods == "pause":
            return self._pause(state, detail or DOMAIN_PODS_CHECK_NAME), None
        if self._monitoring_load_gate()[0]:
            return state, None
        # None = decoys off; a list (possibly empty) = decoys on for this cycle.
        decoys = state.cycle_decoys if state.cycle_decoy_seed is not None else None
        vm_state = self._vm_domain_state_blocker(scenario_id, decoys)
        if vm_state is not None:
            return self._pause(state, vm_state), None
        if self._preflight_applies(scenario_id):
            now = self.clock.now().astimezone(timezone.utc)
            buffer_start = (
                parse_utc(state.cycle_buffer_started_at, field="cycle_buffer_started_at")
                if state.cycle_buffer_started_at
                else None
            )
            # A failing tunnel_ping_lost gets the 12-24 procedure once more before the verdict stands
            # (TunnelPingRecheck). A passing recheck collects every other row again at once (R6 means clean right
            # before t1, and the first values are a wait old), without pinging the tunnel again. That collect then
            # meets the incident sweep as before, so open incidents left beside a recovered tunnel still get swept
            # (12-29 16:49 F82-R failed on both); the collect after the sweep is judged on its own tunnel reading.
            recheck = TunnelPingRecheck(
                delay_sec=self.tunnel_ping_recheck_delay_sec, sleep=self._sleep, clock=self.clock.now
            )

            def judge(at: datetime) -> PreflightVerdict:
                return self._evaluate_preflight(
                    at, waited_sec=0, decoys=decoys, buffer_start=buffer_start, scenario_id=scenario_id,
                    tunnel_recheck=recheck,
                )

            try:
                verdict = judge(now)
                if recheck.recollect_due:
                    # A new now: the probe holds the loadgen summary to 30 s of it, and the R6 window ends there.
                    now = self.clock.now().astimezone(timezone.utc)
                    recheck.stage = "recollect"
                    verdict = judge(now)
                if not verdict.is_clean and self._sweep_lingering_incidents(verdict):
                    if recheck.waited:
                        now = self.clock.now().astimezone(timezone.utc)
                    recheck.stage = "after_sweep"
                    verdict = judge(now)
            except Exception as error:
                return (
                    self._pause(state, f"preflight probe failed for {scenario_id}: {error}"),
                    None,
                )
            if not verdict.is_clean:
                tunnel = recheck.detail()
                return (
                    self._restart_cycle(
                        state,
                        f"preflight not clean at buffer end ({verdict.verdict}): "
                        f"{self._not_clean_detail(verdict)}" + (f"; {tunnel}" if tunnel else ""),
                    ),
                    None,
                )
            if recheck.waited:
                # The recheck waited: the start window may have closed meanwhile (review-tunnel-c). Same check and the
                # same way out as at the gate's start.
                window, window_reason, _ = self._start_window_gate(scenario_id, self.clock.now(), "injection")
                if window != "go":
                    return self._pause(state, window_reason or "start cap"), None
        return None, verdict

    def _enter_cycle_running(
        self, state: LiveQueueState, run, verdict: PreflightVerdict | None
    ) -> LiveQueueState:
        if verdict is not None:
            self._write_preflight(run.run_id, verdict)
        self._write_archive_state(run.run_id)
        self._write_vm_pair_state(
            run.run_id, state.current_scenario_id or state.scenario_ids[state.next_index], state.cycle_decoys
        )
        # Decoys are final once the buffer opened; bind them to the run so the
        # capture forwards --decoys-json into meta.json.
        self._write_cycle_decoys(run.run_id, state)
        # Bind the topology bundle to this run so capture forwards --topology-bundle.
        self._write_topology_bundle_marker(run.run_id)
        now = self.clock.now()
        state = state.model_copy(
            update={
                "phase": "running",
                "current_run_id": run.run_id,
                "phase_started_at": self._format(now),
                "expected_transition_at": None,
                "reason": None,
                "updated_at": self._format(now),
            }
        )
        self._write(state)
        return state

    def _tick_cycle_running(self, state: LiveQueueState, current) -> LiveQueueState:
        """Watch the injection; on clean success enter cooldown, on a dirty run
        pause (cleanup not guaranteed), on any other failure restart the cycle.

        ``current`` is the runner's run snapshot, taken on the loop thread."""
        if current is not None and current.run_id == state.current_run_id:
            if current.status in {"running", "cleanup_running"}:
                return state
            if current.dirty:
                return self._pause(
                    state, self._with_run_reason(f"DIRTY run: {current.run_id}", current.run_id)
                )
            if current.status != "succeeded":
                return self._restart_or_cap_pause(
                    state,
                    self._with_run_reason(
                        f"scenario evidence failed: {current.run_id}", current.run_id
                    ),
                )
        elif self.runner.coordinator.snapshot().active_lease is not None:
            return state
        evidence_error = self._controller_evidence_error(state.current_run_id)
        if evidence_error is not None:
            evidence_error = self._with_run_reason(evidence_error, state.current_run_id)
            if "did not recover cleanly" in evidence_error:
                return self._pause(state, evidence_error)
            return self._restart_or_cap_pause(state, evidence_error)
        job = self._capture_job(state.current_run_id)
        if job is None:
            if capture_enabled():
                return self._pause(state, f"capture was not scheduled: {state.current_run_id}")
            # 스모크 패스 × 사이클: 캡처 잡이 없는 것이 정상이다. t2 는 캡처 계약이
            # 아니라 쿨다운 시계의 기점으로만 쓰이므로 주입 종료 직후(지금)로 둔다.
            t2 = self.clock.now()
        else:
            t2 = parse_utc(job.t2, field="t2")
        now = self.clock.now()
        # Write phases.json at cooldown ENTRY (t2), not cooldown end. All phase
        # boundaries are deterministic once t2 is known (cooldown.end = t2 +
        # CYCLE_COOLDOWN_DURATION), and the capture job fires at t2 + POST_WINDOW
        # (20m). When cooldown (30m) > POST_WINDOW, a cooldown-end write lands
        # after the capture invoker already built its args → --phases-json
        # missing, only --topology-bundle present → capture aborts. Writing here
        # guarantees phases.json exists well before any capture fire. (2026-07-25,
        # exposed on the production run — shortened smoke cooldown 5m<20m hid it.)
        if capture_enabled():
            self._write_cycle_phases(state)
        self._record_monitoring_window(state, t2)
        state = state.model_copy(
            update={
                "phase": "cycle_cooldown",
                "phase_started_at": self._format(now),
                "expected_transition_at": self._format(t2 + CYCLE_COOLDOWN_DURATION),
                "reason": None,
                "updated_at": self._format(now),
            }
        )
        self._write(state)
        return state

    def _tick_cycle_cooldown(self, state: LiveQueueState) -> LiveQueueState:
        """Hold the 30m recovery/settle window, then hand off to capture. Data
        already lives in the stores, so a runner restart just re-enters here and
        waits out the remaining time. phases.json was already written at cooldown
        entry (t2); re-write here is idempotent and covers a restart-mid-cooldown
        that skipped the entry write."""
        if not self._transition_due(state):
            return state
        # Decoys left changed through the recording are put back after it (D1 (b)), a minute past its end (L-C).
        if any(_may_hold_change(record) for record in state.cycle_decoys) and self.clock.now() < (
            parse_utc(state.expected_transition_at, field="expected_transition_at") + HELD_REVERT_AFTER_CAPTURE_END
        ):
            return state
        state, failed = self._revert_held_decoys(state)
        if failed is not None:
            return self._pause(state, failed)
        if capture_enabled():
            self._write_cycle_phases(state)
        now = self.clock.now()
        state = state.model_copy(
            update={
                "phase": "waiting_capture",
                "phase_started_at": self._format(now),
                "expected_transition_at": None,
                "updated_at": self._format(now),
            }
        )
        self._write(state)
        return state

    def _tick_cycle_capture(self, state: LiveQueueState) -> LiveQueueState:
        """Wait for capture completion, thaw the trainer, then start the next
        cycle. Capture retries are owned by the scheduler; a terminal failure
        pauses, and resume then retries that capture only (``resume``,
        ``_capture_retry_check``) while 119 still holds the window."""
        assert state.current_run_id is not None
        if capture_enabled():
            job = self._capture_job(state.current_run_id)
            if job is None:
                return self._pause(state, f"capture job disappeared: {state.current_run_id}")
            if job.status == "failed":
                label = (
                    "capture retry failed"
                    if state.pending_retry_capture_run_id == state.current_run_id
                    else "capture failed"
                )
                return self._pause(state, f"{label}: {state.current_run_id}: {job.failure}")
            if job.status != "completed":
                return state
            if not (
                self.runner.artifact_store.root / state.current_run_id / "capture-complete.json"
            ).is_file():
                return self._pause(state, f"capture completion evidence missing: {state.current_run_id}")
        # 스모크 패스는 캡처 산출물 없이 곧장 다음 사이클로 — 면제·해동은 동일하게 수행한다.
        # Exempt this completed run from the next cycle's clean-window overlap gate
        # (its captured residue is separated by the next reset + 2h normal lead-in).
        self._write_cycle_clean_window_excuse(
            state.current_run_id,
            state.current_scenario_id or state.scenario_ids[state.next_index],
            "cycle-complete",
        )
        # Topology capture ends with the cycle (trainer thaw point).
        self._stop_cycle_topology()
        self._thaw_trainer()
        completed = [*state.completed_run_ids, state.current_run_id]
        next_index = state.next_index + 1
        first_gate = state.first_gate_passed or state.next_index == 0
        now = self.clock.now()
        base = {
            "completed_run_ids": completed,
            "next_index": next_index,
            "first_gate_passed": first_gate,
        }
        if next_index >= len(state.scenario_ids):
            return self._complete(state.model_copy(update=base))
        state = state.model_copy(
            update={
                **base,
                "phase": "cycle_reset",
                "current_scenario_id": None,
                "current_run_id": None,
                "cycle_started_at": None,
                "cycle_buffer_started_at": None,
                "cycle_golden_id": None,
                "cycle_golden_sha256": None,
                "cycle_golden_stream": None,
                "cycle_seasonal_window": None,
                "cycle_decoy_seed": None,
                "cycle_decoy_policy_sha256": None,
                "cycle_decoys": [],
                "pending_retry_capture_run_id": None,
                "phase_started_at": self._format(now),
                "expected_transition_at": self._format(now),
                "reason": None,
                "updated_at": self._format(now),
            }
        )
        self._write(state)
        return state

    def _capture_window(self, run_id: str, job: CaptureJob) -> tuple[str, str]:
        """The window the capture script actually exports: phases.json
        [capture_start, capture_end] in cycle mode, else the job's t1-10m, t2+20m."""
        path = self.runner.artifact_store.root / run_id / "phases.json"
        try:
            document = json.loads(path.read_text(encoding="utf-8"))
            start, end = document["capture_start"], document["capture_end"]
            parse_utc(start, field="capture_start")
            parse_utc(end, field="capture_end")
            return start, end
        except Exception:
            return job.capture_start, job.capture_end

    def _capture_retry_check(self, state: LiveQueueState) -> tuple[bool, str] | None:
        """Whether a paused cycle's resume should retry only the capture.

        None when it does not apply: no run, no failed capture job, the pause was
        not taken while waiting for the capture, or the run's own evidence is bad
        (then the cycle restarts as before). (False, why) when it applies but 119
        may no longer hold the whole window. (True, detail) otherwise; detail
        goes into the queue reason.
        """
        run_id = state.current_run_id
        if run_id is None or not capture_enabled():
            return None
        job = self._capture_job(run_id)
        if job is None or job.status != "failed":
            return None
        if state.paused_from_phase is None:
            # Paused by a runner from before paused_from_phase: only the capture
            # tick's own reasons say the pause came from waiting for the capture.
            if not (state.reason or "").startswith(
                (f"capture failed: {run_id}:", f"capture retry failed: {run_id}:")
            ):
                return None
        elif state.paused_from_phase != "waiting_capture":
            return None
        if self._controller_evidence_error(run_id) is not None:
            return None
        start, end = self._capture_window(run_id, job)
        age = self.clock.now() - parse_utc(start, field="capture_start")
        age_h = age.total_seconds() / 3600
        margin_h = CAPTURE_RETRY_TTL_MARGIN.total_seconds() / 3600
        refused = f"capture-only retry refused for {run_id}: window start {start} is {age_h:.1f}h old"
        tail = f"(last failure: {job.failure}); re-injecting"
        try:
            retention = self._capture_retention(start, end)
        except Exception as error:
            fallback_h = CAPTURE_RETRY_FALLBACK_MAX_AGE.total_seconds() / 3600
            why = f"retention check failed ({type(error).__name__}: {str(error)[:200]})"
            if age > CAPTURE_RETRY_FALLBACK_MAX_AGE:
                return False, f"{refused}, {why}, past the fallback limit {fallback_h:g}h {tail}"
            limit_text = f"{why}, within the fallback limit {fallback_h:g}h"
        else:
            unreadable = retention.get("unreadable") or []
            if unreadable:
                names = ", ".join(f"{u['table']} ({u['error']})" for u in unreadable[:3])
                more = f" and {len(unreadable) - 3} more" if len(unreadable) > 3 else ""
                return (
                    False,
                    f"{refused}; retention of {len(unreadable)} captured table(s) could not be read: "
                    f"{names}{more} {tail}",
                )
            shortest = retention.get("shortest")
            # 가장 짧은 보존: CH 표의 최단 TTL 과 VictoriaMetrics 보존 가운데 작은 쪽. CH 에 TTL 이 없으면 VM 보존.
            stores = [("victoriametrics retention", CAPTURE_RETRY_VM_RETENTION)]
            if shortest is not None:
                stores.append((shortest["table"], timedelta(seconds=int(shortest["ttl_seconds"]))))
            name, ttl = min(stores, key=lambda x: (x[1], x[0]))
            limit = ttl - CAPTURE_RETRY_TTL_MARGIN
            ttl_h = ttl.total_seconds() / 3600
            limit_h = limit.total_seconds() / 3600
            basis = (f"shortest retention {name} {ttl_h:.1f}h minus "
                     f"{margin_h:g}h margin = limit {limit_h:.1f}h")
            if shortest is None:
                basis += " (no captured ClickHouse table has a TTL)"
            if age > limit:
                return False, f"{refused}, past the {basis}, so its oldest rows may be gone {tail}"
            limit_text = basis
        return (
            True,
            f"resumed: capture-only retry of {run_id} over the unchanged window "
            f"{start}..{end}, possible only while 119 still holds it: window start "
            f"{age_h:.1f}h old, {limit_text}; last failure: {job.failure}",
        )

    def _capture_retention(self, start: str, end: str) -> dict[str, Any]:
        """Retention of every ClickHouse table the capture would take for the
        window, from the trusted capture script (no table data is read)."""
        script = self.required_paths["capture_script"]
        result = subprocess.run(
            [str(script), "--retention-check", "--window-start", start, "--window-end", end],
            capture_output=True, text=True, timeout=300,
        )
        if result.returncode != 0:
            raise RuntimeError(_tail(result.stderr or result.stdout))
        document = json.loads(result.stdout)
        if not isinstance(document, dict) or "tables" not in document:
            raise RuntimeError("retention check printed no table list")
        return document

    def _rearm_capture(self, state: LiveQueueState, detail: str) -> LiveQueueState:
        assert state.current_run_id is not None
        self.runner.capture_scheduler.rearm(state.current_run_id)
        now = self._format(self.clock.now())
        return state.model_copy(
            update={
                "phase": "waiting_capture",
                "pending_retry_capture_run_id": state.current_run_id,
                "phase_started_at": now,
                "expected_transition_at": None,
                "reason": detail,
                "updated_at": now,
            }
        )

    def _write_cycle_clean_window_excuse(
        self, run_id: str, scenario_id: str, reason: str
    ) -> None:
        """Exempt a cycle run from the v2 clean-window overlap gate.

        The continuous cycle (reset + 2h normal + buffer) guarantees separation
        on its own time axis, so a prior cycle run left inside live_probes'
        30m overlap window must not block the next injection. Reuses the existing
        ``clean-window-excused.json`` marker honoured by
        ``LiveProbes._overlap_evidence``. Cycle mode only."""
        marker = self.runner.artifact_store.root / run_id / "clean-window-excused.json"
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "scenario_id": scenario_id,
                    "reason": reason,
                    "excused_at": self._format(self.clock.now()),
                },
                sort_keys=True,
            )
            + "\n",
            encoding="utf-8",
        )

    def _start_window(self, scenario_id: str) -> tuple[object | None, object | None]:
        """(floor, cap) of the scenario in the live controller registry (START_FLOOR_KEY, START_CAP_KEY), None for a
        bound it does not have. No registry configured, or one that cannot be read, gives (None, None): the executors
        still refuse outside the window, the queue only loses the early stop (and restarts the cycle on the refusal)."""
        if self.scenario_registry_path is None:
            return None, None
        try:
            registry = json.loads(Path(self.scenario_registry_path).read_text(encoding="utf-8"))
            controller = (registry.get("controllers") or {}).get(scenario_id)
        except Exception as error:
            logger.warning("start window unreadable for %s: %s: %s", scenario_id, type(error).__name__, error)
            return None, None
        if not isinstance(controller, dict):
            return None, None
        return controller.get(START_FLOOR_KEY), controller.get(START_CAP_KEY)

    def _start_cap(self, scenario_id: str) -> object | None:
        """The scenario's START_CAP_KEY (see _start_window)."""
        return self._start_window(scenario_id)[1]

    def _start_window_gate(
        self, scenario_id: str, at: datetime, what: str, *, may_wait: bool = False
    ) -> tuple[str, str | None, timedelta | None]:
        """("go", None, None), ("wait", reason, how long) or ("pause", reason, None) for ``scenario_id``'s injection
        starting at ``at``. Only a caller that may hold (``may_wait``) gets "wait", and only for a floor at most
        START_FLOOR_MAX_WAIT away."""
        floor, cap = self._start_window(scenario_id)
        if floor is None and cap is None:
            return "go", None, None
        position, floor_at = start_window_position(floor, cap, at)
        if position == "inside":
            return "go", None, None
        aware = at if at.tzinfo else at.replace(tzinfo=timezone.utc)
        local = aware.astimezone(ZoneInfo("Asia/Seoul")).strftime("%Y-%m-%d %H:%M")
        if position == "after_cap":
            reason = (
                f"start cap: {scenario_id} {what} {local} KST is after its "
                f"{START_CAP_KEY} {cap!r}; not starting it (hold it for a day it fits, or cancel)"
            )
        elif position == "unreadable":
            reason = (
                f"start cap: {scenario_id} {what} {local} KST: its start window ({START_FLOOR_KEY} {floor!r}, "
                f"{START_CAP_KEY} {cap!r}) is unreadable; not starting it (fix controllers.json)"
            )
        else:
            assert floor_at is not None
            gap = floor_at - aware
            if may_wait and gap <= START_FLOOR_MAX_WAIT:
                reason = (
                    f"start floor: {scenario_id} {what} {local} KST is before its {START_FLOOR_KEY} {floor!r}; "
                    f"holding the cycle start {math.ceil(gap.total_seconds() / 60)} min"
                )
                logger.warning("live queue: %s", reason)
                return "wait", reason, gap
            further = f" by more than {int(START_FLOOR_MAX_WAIT.total_seconds() // 60)} min" if may_wait else ""
            reason = (
                f"start cap: {scenario_id} {what} {local} KST is before its {START_FLOOR_KEY} {floor!r}{further}; "
                "not starting it (start it nearer its window, or cancel)"
            )
        logger.warning("live queue: %s", reason)
        return "pause", reason, None

    def _restart_or_cap_pause(self, state: LiveQueueState, reason: str) -> LiveQueueState:
        """A run the executor refused for its start window is not retried by a cycle restart: every restart only starts
        later. Pause with the refusal; any other failure restarts the cycle as before."""
        if any(key in reason for key in START_WINDOW_KEYS):
            return self._pause(state, f"start cap: executor refused the injection: {reason}")
        return self._restart_cycle(state, reason)

    def _restart_cycle(self, state: LiveQueueState, reason: str) -> LiveQueueState:
        """Restart the current scenario's cycle from trainer_reset. Two
        consecutive restarts are allowed; the third pauses (spec §2.2)."""
        scenario_id = state.current_scenario_id or state.scenario_ids[state.next_index]
        # Held VM decoys of the abandoned cycle are put back before its records are dropped (D1 (b)).
        state, held_failure = self._revert_held_decoys(state, "before the cycle restart")
        if held_failure is not None:
            return self._pause(state, held_failure)
        # The abandoned cycle's topology collector stops now; the fresh cycle_reset
        # starts a new one.
        self._stop_cycle_topology()
        # Read the run's effect window before the excuse marker below creates
        # its directory (a missing directory means nothing was applied).
        now = self.clock.now()
        settle_until = self._settle_not_before(state.current_run_id, now)
        # A run that actually started must not linger in the next cycle's overlap
        # window; excuse it before rewinding (only when injection reached a run).
        if state.current_run_id is not None:
            self._write_cycle_clean_window_excuse(
                state.current_run_id, scenario_id, "cycle-restart"
            )
        count = state.cycle_restart_counts.get(scenario_id, 0) + 1
        if count > MAX_CYCLE_RESTARTS:
            return self._pause(
                state, f"cycle restart budget exhausted for {scenario_id}: {reason}"
            )
        # The next 2h normal window is the case's clean baseline. Starting it
        # the moment an injected run gives up let that run's recovery echo
        # (incidents, error tails, restarts) into the baseline: F50-R's dump
        # was discarded for it on 2026-10-13. Hold cycle_reset until the run's
        # effect has ended plus the same cooldown a successful cycle gets.
        reset_at = max(now, settle_until) if settle_until is not None else now
        restart_reason = f"cycle restart {count}/{MAX_CYCLE_RESTARTS}: {reason}"
        if reset_at > now:
            restart_reason += f" (normal window held until {self._format(reset_at)})"
        logger.warning("live queue %s: %s", state.queue_id, restart_reason)
        state = state.model_copy(
            update={
                "phase": "cycle_reset",
                "current_scenario_id": None,
                "current_run_id": None,
                "cycle_started_at": None,
                "cycle_buffer_started_at": None,
                "cycle_golden_id": None,
                "cycle_golden_sha256": None,
                "cycle_golden_stream": None,
                "cycle_seasonal_window": None,
                "cycle_decoy_seed": None,
                "cycle_decoy_policy_sha256": None,
                "cycle_decoys": [],
                "cycle_restart_counts": {**state.cycle_restart_counts, scenario_id: count},
                "phase_started_at": self._format(now),
                "expected_transition_at": self._format(reset_at),
                "reason": restart_reason,
                "updated_at": self._format(now),
            }
        )
        self._write(state)
        return state

    def _runner_engaged(self) -> bool:
        """The queue's "someone else holds the testbed" check.

        Besides a running run and a held lease, a manual start that is still
        preparing its capsule off the loop counts: it has passed the runner's
        own gate but has neither a run nor a lease yet, and a golden restore or
        injection decided now would overlap it (review 2 N1, the reverse of R3).
        The manual route checks ``injection_reserved`` and the runner sets
        ``is_starting`` with no await in between, so whichever side moves first
        on the loop, the other sees it."""
        return (
            self.runner.is_busy
            or bool(getattr(self.runner, "is_starting", False))
            or self.runner.coordinator.snapshot().active_lease is not None
        )

    def _settle_not_before(self, run_id: str | None, now: datetime) -> datetime | None:
        """When a fresh normal window may start after ``run_id``.

        The run's effect end plus CYCLE_COOLDOWN_DURATION, the settle a
        successful cycle already gets after t2. None when the run never touched
        the testbed (no run directory, or one that proves no effect was
        applied). An effect whose end is unknown or still open counts as ending
        now: the caller only gets here once the run has stopped.
        """
        if run_id is None:
            return None
        run_dir = self.runner.artifact_store.root / run_id
        if not run_dir.is_dir():
            return None
        try:
            intervals = _run_intervals(run_dir)
        except Exception:
            intervals = [(now, now)]
        if not intervals:
            return None
        effect_end = min(max(end for _, end in intervals), now)
        return effect_end + CYCLE_COOLDOWN_DURATION

    def _recent_settle_not_before(self, now: datetime) -> datetime | None:
        """Latest settle over runs whose directory changed recently.

        A run directory is touched by every artifact the run writes, cleanup
        and manual cleanup included, so a run whose effect could still need
        settling has an mtime within the cooldown of now. Older ones are past
        it by construction and are not read."""
        root = self.runner.artifact_store.root
        horizon = now.timestamp() - CYCLE_COOLDOWN_DURATION.total_seconds() - 600
        latest: datetime | None = None
        try:
            entries = list(root.iterdir())
        except OSError:
            return None
        for run_dir in entries:
            try:
                if not run_dir.is_dir() or run_dir.stat().st_mtime < horizon:
                    continue
            except OSError:
                continue
            if not _is_run_directory(run_dir):
                continue
            settle = self._settle_not_before(run_dir.name, now)
            if settle is not None and (latest is None or settle > latest):
                latest = settle
        return latest

    def _with_run_reason(self, message: str, run_id: str | None) -> str:
        """Append the run's own failure reason (controller reason, which carries
        the profile's stderr) so the queue says why, not only which run."""
        if run_id is None:
            return message
        detail = self._controller_retry_reason(run_id)
        if not detail or detail in message:
            return message
        return f"{message}: {detail}"

    def _transition_due(self, state: LiveQueueState) -> bool:
        if state.expected_transition_at is None:
            return True
        now = self.clock.now().astimezone(timezone.utc)
        return now >= parse_utc(state.expected_transition_at, field="expected_transition_at")

    def _cycle_health_error(self) -> str | None:
        if self.cycle_health_probe is None:
            return None
        return self.cycle_health_probe()

    def _freeze_trainer(self) -> None:
        """Freeze the trainer at buffer start. No-op unless golden reset is on."""
        if not self.golden_reset_enabled:
            return
        self._run_restore(["--freeze"], timeout=60)

    @staticmethod
    def _parse_golden_result(
        result: "subprocess.CompletedProcess[str] | None",
    ) -> dict[str, str | None] | None:
        """Best-effort golden identity from the restore script's JSON stdout.

        restore-golden-state.sh emits golden_dir and golden_sha256 (the sha256 of
        the dump it restored, spec §2.2). phases.json trainer_reset carries both
        and the capture copies them into the recording meta. A restore script
        that predates the digest, or a value that is not a 64-char lowercase hex
        digest, leaves golden_sha256 null rather than failing the cycle.
        """
        if result is None:
            return None
        try:
            payload = json.loads((result.stdout or "").strip() or "{}")
        except Exception:
            return None
        if not isinstance(payload, dict):
            return None
        golden_dir = payload.get("golden_dir")
        sha256 = payload.get("golden_sha256")
        return {
            "id": Path(golden_dir).name if isinstance(golden_dir, str) and golden_dir else None,
            "sha256": sha256 if isinstance(sha256, str) and _SHA256_HEX.fullmatch(sha256) else None,
        }

    @staticmethod
    def _parse_golden_stream(
        result: "subprocess.CompletedProcess[str] | None",
    ) -> dict[str, Any]:
        """Golden stream generation fields of the restore result (Q19 B).

        restore-golden-state.sh reads, right after the data restore and before the
        observer boots, the active stream generation and the earliest valid_until of
        its artifacts (golden_stream_generation, golden_stream_boot_load_until), and
        stamps restored_at. A restore script that predates them, or a malformed
        value, leaves the field None rather than failing the cycle."""
        empty: dict[str, Any] = {"generation": None, "boot_load_until": None, "restored_at": None}
        if result is None:
            return empty
        try:
            payload = json.loads((result.stdout or "").strip() or "{}")
        except Exception:
            return empty
        if not isinstance(payload, dict):
            return empty
        generation = payload.get("golden_stream_generation")
        until = seasonal_window.parse_utc(payload.get("golden_stream_boot_load_until"))
        restored = seasonal_window.parse_utc(payload.get("restored_at"))
        return {
            "generation": generation
            if isinstance(generation, int) and not isinstance(generation, bool) and generation >= 0
            else None,
            "boot_load_until": seasonal_window.fmt(until),
            "restored_at": seasonal_window.fmt(restored),
        }

    @staticmethod
    def _parse_golden_observer(
        result: "subprocess.CompletedProcess[str] | None",
    ) -> dict[str, Any]:
        """What the rebooted observer's weekly baseline rests on (Q19 덧붙임 2).

        restore-golden-state.sh reads, before the observer boots, the golden active
        generation's periodic profile count (golden_stream_periodic_count) and the
        band strategy sources (observer_band_sources: detection_policy,
        model_binding, artifact_uri, artifact_checksum, coverage_overrides and, once
        the observer is up, artifact_read, artifact_checksum_ok,
        artifact_band_strategy). Malformed or missing values are None; the band
        decision is app.seasonal_window.band_strategy."""
        empty: dict[str, Any] = {"periodic_count": None, "band_sources": None}
        if result is None:
            return empty
        try:
            payload = json.loads((result.stdout or "").strip() or "{}")
        except Exception:
            return empty
        if not isinstance(payload, dict):
            return empty
        count = payload.get("golden_stream_periodic_count")
        sources = payload.get("observer_band_sources")
        return {
            "periodic_count": count
            if isinstance(count, int) and not isinstance(count, bool) and count >= 0
            else None,
            "band_sources": sources if isinstance(sources, dict) else None,
        }

    def _cycle_restore_records(
        self, golden: dict[str, Any] | None, now: datetime
    ) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
        """Golden stream validity and the 21-day seasonal window of this restore.

        Both describe the observer the restore just rebooted, so both are None
        when no golden restore ran. Recording only: a failure here is written
        into the record, never into the cycle (fail-open)."""
        if not self.golden_reset_enabled:
            return None, None
        stream = dict((golden or {}).get("stream") or {})
        observer = dict((golden or {}).get("observer") or {})
        restored_at = seasonal_window.parse_utc(stream.get("restored_at")) or now
        until = seasonal_window.parse_utc(stream.get("boot_load_until"))
        if until is not None:
            # The observer boot-loads the golden generation only while every artifact
            # of it is unexpired (valid_until_ms <= now is refused); past
            # boot_load_until it waits for the trainer's next generation.
            valid = restored_at < until
        elif stream.get("generation") is not None:
            # Generation read but no positive valid_until: nothing of it expires.
            valid = True
        else:
            valid = None
        band = seasonal_window.band_strategy(observer.get("band_sources"))
        periodic_count = observer.get("periodic_count")
        golden_stream = {
            "generation": stream.get("generation"),
            "boot_load_until": seasonal_window.fmt(until),
            "restored_at": seasonal_window.fmt(restored_at),
            "valid": valid,
            "periodic_count": periodic_count,
            "band_strategy": {**band, "sources": observer.get("band_sources")},
        }
        try:
            seasonal = seasonal_window.compute(
                restored_at,
                runs_root=self.runner.artifact_store.root,
                outages_path=self.observation_outages_path,
                days=self.seasonal_backfill_days,
            )
        except Exception as error:  # recording only; never block the cycle
            seasonal = {"status": "error", "error": f"{type(error).__name__}: {error}"}
        # Whether these cells can reach judgement at all (auto_single + no periodic profiles).
        seasonal["judgement"] = seasonal_window.judgement(band, periodic_count)
        return golden_stream, seasonal

    def _scenario_entry(self, scenario_id: str | None) -> dict[str, Any] | None:
        """The scenario-metadata entry (domain, scoring) that decides which hand-written testbed
        faults touch this recording's path (seasonal_window.fault_applies). None when unreadable:
        the fault then counts (recording only, never blocks)."""
        if not scenario_id:
            return None
        try:
            registry = json.loads(self.runner.scenario_metadata_path.read_text(encoding="utf-8"))
            entry = (registry.get("scenarios") or {}).get(scenario_id)
        except Exception:
            return None
        return entry if isinstance(entry, dict) else None

    def _write_cycle_phases(self, state: LiveQueueState) -> None:
        """Write <run-id>/phases.json (spec §2.2 phases[]) so the capture invoker
        forwards it as --phases-json. Boundaries are the actual recorded cycle
        times; injection/cooldown derive from the capture job's t1/t2."""
        run_id = state.current_run_id
        if run_id is None or state.cycle_started_at is None:
            return
        job = self._capture_job(run_id)
        if job is None:
            return
        t1, t2 = job.t1, job.t2
        cycle_start = state.cycle_started_at
        buffer_start = state.cycle_buffer_started_at or cycle_start
        cooldown_end = self._format(
            parse_utc(t2, field="t2") + CYCLE_COOLDOWN_DURATION
        )
        golden_stream = state.cycle_golden_stream or {}
        seasonal = state.cycle_seasonal_window
        if isinstance(seasonal, dict) and seasonal.get("status") == "ok":
            seasonal = seasonal_window.with_overlap(
                seasonal,
                parse_utc(t1, field="t1"),
                parse_utc(t2, field="t2"),
                scenario=self._scenario_entry(state.current_scenario_id),
            )
        document = {
            "schema_version": "2.0",
            "timeline": "continuous",
            "run_id": run_id,
            "scenario_id": state.current_scenario_id,
            "capture_start": cycle_start,
            "capture_end": cooldown_end,
            "phases": [
                {
                    "phase": "trainer_reset",
                    "at": cycle_start,
                    "golden_id": state.cycle_golden_id,
                    "golden_sha256": state.cycle_golden_sha256,
                    "golden_stream_generation": golden_stream.get("generation"),
                    "golden_stream_boot_load_until": golden_stream.get("boot_load_until"),
                    "golden_stream_valid": golden_stream.get("valid"),
                    "golden_stream_periodic_count": golden_stream.get("periodic_count"),
                    "observer_band_strategy": golden_stream.get("band_strategy"),
                    "seasonal_window": seasonal,
                },
                {"phase": "normal", "start": cycle_start, "end": buffer_start},
                {"phase": "buffer", "start": buffer_start, "end": t1},
                {"phase": "injection", "start": t1, "end": t2},
                {"phase": "cooldown", "start": t2, "end": cooldown_end},
            ],
        }
        path = self.runner.artifact_store.root / run_id / "phases.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, raw = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                json.dump(document, stream, indent=2, sort_keys=True)
                stream.write("\n")
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(raw, path)
        finally:
            with suppress(FileNotFoundError):
                os.unlink(raw)
        # The topology collector stops at the same capture_end phases.json names.
        self._bind_topology_window_end(cooldown_end)

    def _cycle_topology_dir(self, state: LiveQueueState) -> Path:
        return (
            self.runner.artifact_store.root
            / "cycle-topology"
            / f"{state.queue_id}-{state.next_index}"
        )

    def _start_cycle_topology(self, state: LiveQueueState) -> None:
        """Start the per-cycle topology snapshot collector. Fail-open: a factory
        or start error must never block the cycle."""
        if self.topology_collector_factory is None:
            return
        self._stop_cycle_topology()
        try:
            bundle_dir = self._cycle_topology_dir(state)
            # A restart reuses the same bundle dir (queue_id-next_index); wipe any
            # prior instance's files first so the fresh manifest exactly describes
            # the directory contents (capture ingest contract: manifest covers all).
            if bundle_dir.exists():
                shutil.rmtree(bundle_dir)
            collector = self.topology_collector_factory(bundle_dir)
            self._topology_collector = collector

            def start() -> None:
                # Runs on the loop, possibly after this tick moved on: undo the
                # binding on failure so no empty bundle is tied to a run.
                try:
                    collector.start()
                except Exception:
                    if self._topology_collector is collector:
                        self._topology_collector = None

            self._call_on_event_loop(start)
        except Exception:
            self._topology_collector = None

    def _call_on_event_loop(self, fn: Callable[[], object]) -> None:
        """Run a loop-bound call (create_task) from wherever the tick runs.

        On the loop thread it runs now. From a tick's worker thread it is queued
        on the loop ahead of the tick's own completion, so it has run by the
        time the awaiting tick resumes."""
        try:
            asyncio.get_running_loop()
            on_loop = True
        except RuntimeError:
            on_loop = False
        loop = self._event_loop
        if on_loop or loop is None or loop.is_closed():
            fn()
        else:
            loop.call_soon_threadsafe(fn)

    def _stop_cycle_topology(self) -> None:
        collector = self._topology_collector
        if collector is None:
            return
        with suppress(Exception):
            collector.stop()
        self._topology_collector = None

    def _bind_topology_window_end(self, capture_end: str) -> None:
        """Tell this cycle's topology collector where the capture window ends
        (fail-open). Snapshots after it fall outside the case window, and their
        24h topology queries overlapped the capture's ClickHouse exports on 119
        (v4 TOPO). Collectors without the hook keep running as before."""
        collector = self._topology_collector
        if collector is None:
            return
        with suppress(Exception):
            collector.set_window_end(parse_utc(capture_end, field="capture_end"))

    def _write_topology_bundle_marker(self, run_id: str) -> None:
        """Point the capture invoker at this cycle's topology bundle (fail-open,
        same pattern as preflight/phases markers). Cycle mode only."""
        collector = self._topology_collector
        if collector is None:
            return
        with suppress(Exception):
            collector.set_run_id(run_id)
        bundle_dir = getattr(collector, "bundle_dir", None)
        if bundle_dir is None:
            return
        path = self.runner.artifact_store.root / run_id / "topology-bundle.path"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"{bundle_dir}\n", encoding="utf-8")

    # ------------------------------------------------------------------
    # Decoy deployments inside the cycle (U7, cycle mode only)
    # ------------------------------------------------------------------
    def _decoy_policy(self, *, reload: bool = False):
        """(policy, sha256) of the decoy registry, or None when decoys are off."""
        if self.decoy_policy_path is None:
            return None
        cached = getattr(self, "_decoy_policy_cache", None)
        if cached is None or reload:
            cached = load_decoy_policy(self.decoy_policy_path)
            self._decoy_policy_cache = cached
        return cached

    def _decoy_executor_for(self, policy) -> object:
        if self._decoy_executor is None:
            # VM targets (civil-petition, review rv-t4o M3) go through the operator CLI, the rest through kubectl.
            self._decoy_executor = CompositeDecoyExecutor(KubectlDecoyExecutor(policy), VmDecoyExecutor())
        return self._decoy_executor

    def _plan_cycle_decoys(
        self, state: LiveQueueState, scenario_id: str, cycle_start: datetime
    ) -> tuple[int | None, str | None, list[DecoyRecord]]:
        """Seeded schedule for this cycle. The seed comes from values the
        recording keeps (queue, scenario, cycle start), so the same inputs give
        the same decoys; it is also written next to the run."""
        loaded = self._decoy_policy(reload=True)
        if loaded is None:
            return None, None, []
        policy, policy_sha256 = loaded
        cycle_start_text = self._format(cycle_start)
        seed = cycle_seed(self.decoy_seed_base, state.queue_id, scenario_id, cycle_start_text)
        registry = json.loads(self.runner.scenario_metadata_path.read_text(encoding="utf-8"))
        scenario = (registry.get("scenarios") or {}).get(scenario_id) or {}
        records = build_schedule(
            policy,
            seed=seed,
            scenario_id=scenario_id,
            scenario=scenario,
            cycle_start=parse_utc(cycle_start_text, field="cycle_start"),
            buffer_start=parse_utc(cycle_start_text, field="cycle_start") + CYCLE_NORMAL_DURATION,
        )
        return seed, policy_sha256, records

    async def _advance_decoys(self, state: LiveQueueState) -> LiveQueueState:
        """One step of the decoy schedule per tick, never blocking on a rollout.

        A rolling decoy is polled (one ``get``) until healthy or past the rollout
        timeout, then undone. Only one decoy is in flight at a time. A decoy whose
        time passed while the runner was away runs late only within the policy's
        late limit and never after the near-fault window closes; otherwise it is
        recorded as skipped, not silently dropped."""
        loaded = self._decoy_policy()
        if loaded is None or not state.cycle_decoys:
            return state
        policy, _ = loaded
        executor = self._decoy_executor_for(policy)
        now = self.clock.now().astimezone(timezone.utc)
        records = list(state.cycle_decoys)
        changed = False
        for index, record in enumerate(records):
            if record.status != "rolling":
                continue
            records[index] = await self._poll_decoy(executor, record, now, self._decoy_timeout(executor, record, policy))
            changed = changed or records[index] != record
            if records[index].status == "rolling":
                return self._store_decoys(state, records) if changed else state
        cycle_start = parse_utc(state.cycle_started_at, field="cycle_started_at")
        last_start = (
            cycle_start
            + CYCLE_NORMAL_DURATION
            - timedelta(seconds=policy.windows["near_fault"].end_before_buffer_sec)
        )
        for index, record in enumerate(records):
            if record.status != "planned":
                continue
            planned_at = parse_utc(record.planned_at, field="decoy planned_at")
            if now < planned_at:
                break
            if now > planned_at + timedelta(seconds=policy.late_limit_sec) or now > last_start:
                records[index] = record.model_copy(
                    update={"status": "skipped", "detail": "runner missed the planned time"}
                )
                changed = True
                continue
            records[index] = await self._start_decoy(executor, record, now)
            changed = True
            break
        return self._store_decoys(state, records) if changed else state

    @staticmethod
    def _decoy_timeout(executor, record: DecoyRecord, policy) -> int:
        """A rollout's timeout from the policy; a VM decoy holds its drawn time plus the revert call (T4U)."""
        timeout = getattr(executor, "timeout_sec", None)
        return timeout(record, policy.rollout_timeout_sec) if callable(timeout) else policy.rollout_timeout_sec

    async def _start_decoy(self, executor, record: DecoyRecord, now: datetime) -> DecoyRecord:
        started = record.model_copy(update={"started_at": self._format(now)})
        try:
            changed = await asyncio.to_thread(executor.apply, started)
        except VmDecoyBusy as error:
            # Nothing was changed (an executor's operator session held the VM): skipped, not unsettled (L1).
            return started.model_copy(
                update={"status": "skipped", "finished_at": self._format(self.clock.now()), "detail": str(error)}
            )
        except Exception as error:
            return started.model_copy(
                update={
                    "status": "failed",
                    "finished_at": self._format(self.clock.now()),
                    "detail": f"{type(error).__name__}: {error}",
                    # A VM decoy whose revert failed too may still hold its change (review rv-t4u2 N4).
                    "unsettled": True if isinstance(error, VmDecoyLeftChanged) else record.unsettled,
                }
            )
        if started.kind in VM_KINDS and started.revert == "after_recording":
            # Changed and left so through the buffer, the injection and the cooldown (D1 (b)); reverted when the
            # cooldown ends (_revert_held_decoys). Its finish is the end of the change (the alarm excuse span).
            return started.model_copy(
                update={"status": "held", "finished_at": self._format(self.clock.now()),
                        "changed_paths": list(changed or []), "detail": "changed, held until after the recording"}
            )
        if started.kind in ROLLOUT_KINDS or started.kind in VM_KINDS:
            # A VM decoy holds its change until gap_sec has passed, then the undo call (T4U).
            return started.model_copy(update={"status": "rolling"})
        return started.model_copy(
            update={"status": "applied", "finished_at": self._format(self.clock.now())}
        )

    async def _poll_decoy(
        self, executor, record: DecoyRecord, now: datetime, timeout_sec: int, *, final: bool = False
    ) -> DecoyRecord:
        try:
            done = await asyncio.to_thread(executor.rollout_done, record)
        except Exception as error:
            done = False
            detail = f"{type(error).__name__}: {error}"
        else:
            detail = None
        if done:
            return record.model_copy(
                update={"status": "applied", "finished_at": self._format(now)}
            )
        started = parse_utc(record.started_at or self._format(now), field="decoy started_at")
        if not final and now < started + timedelta(seconds=timeout_sec):
            return record
        reason = "rollout not healthy before the buffer" if final else "rollout timed out"
        try:
            await asyncio.to_thread(executor.undo, record)
        except Exception as error:
            return record.model_copy(
                update={
                    "status": "failed",
                    "finished_at": self._format(now),
                    "detail": f"{reason}; undo failed: {type(error).__name__}: {error}",
                    "unsettled": True if record.node is not None else record.unsettled,
                }
            )
        return record.model_copy(
            update={
                "status": "rolled_back",
                "finished_at": self._format(now),
                "detail": reason if detail is None else f"{reason}; {detail}",
            }
        )

    async def _settle_decoys_at_buffer(self, state: LiveQueueState) -> LiveQueueState:
        """Nothing of the schedule may reach into the buffer: a rollout still in
        flight gets one last check and is undone if unhealthy, and decoys that
        never ran are recorded as skipped."""
        loaded = self._decoy_policy()
        if loaded is None or not state.cycle_decoys:
            return state
        policy, _ = loaded
        executor = self._decoy_executor_for(policy)
        now = self.clock.now().astimezone(timezone.utc)
        records = []
        for record in state.cycle_decoys:
            if record.status == "rolling":
                record = await self._poll_decoy(
                    executor, record, now, policy.rollout_timeout_sec, final=True
                )
            elif record.status == "planned":
                record = record.model_copy(
                    update={"status": "skipped", "detail": "buffer reached before the planned time ran"}
                )
            records.append(record)
        return self._store_decoys(state, records)

    def _revert_held_decoys(
        self, state: LiveQueueState, when: str = "after the recording"
    ) -> "tuple[LiveQueueState, str | None]":
        """Put back every VM decoy of this cycle that may still hold its change: a held one (D1 (b)), one still
        rolling, one whose revert failed (unsettled). At the end of the cooldown (``when`` "after the recording"),
        and before the cycle's records are dropped: a cycle restart, the reset after a resume, a cancel (review
        rv-t4u4 M1). Returns a pause reason when one could not be put back (a person has to look; the CLI's guard
        reverts it by itself at its deadline), else None, with the state holding the new records."""
        if not any(_may_hold_change(record) for record in state.cycle_decoys):
            return state, None
        loaded = self._decoy_policy()
        if loaded is None:
            return state, "VM decoys may hold their change but the decoy policy cannot be read to revert them"
        executor = self._decoy_executor_for(loaded[0])
        records, failures = [], []
        for record in state.cycle_decoys:
            if _may_hold_change(record):
                now = self._format(self.clock.now())
                try:
                    executor.undo(record)
                    record = record.model_copy(
                        update={"status": "applied" if record.status == "held" else "rolled_back",
                                "finished_at": now, "unsettled": None, "detail": f"reverted {when}"}
                    )
                except Exception as error:
                    failures.append(f"{record.id} on {record.node}: {error}")
                    record = record.model_copy(
                        update={"status": "failed", "finished_at": now, "unsettled": True,
                                "detail": f"revert {when} failed: {type(error).__name__}: {error}"}
                    )
            records.append(record)
        state = self._store_decoys(state, records)
        if state.current_run_id is not None:
            self._write_cycle_decoys(state.current_run_id, state)  # the run's record says how each one ended
        if failures:
            return state, (
                "decoy revert failed (the CLI guard reverts it by itself later): " + "; ".join(failures)[:500]
            )
        return state, None

    def _held_guard_blocker(self, state: LiveQueueState, scenario_id: str) -> str | None:
        """Review rv-t4u4 L-A: a held decoy's CLI guard is an absolute deadline drawn from the plan. When the runner
        stood still before the recording (or the gate held), the guard could fall inside this recording and revert
        as root there. Right before the injection, every held guard must outlast the recording: the injection at
        its longest, the cooldown, the revert's wait after it, and a margin. Else the cycle restarts (the restart
        puts the decoy back first)."""
        held = [record for record in state.cycle_decoys if record.status == "held" and record.guard_sec]
        if not held:
            return None
        now = self.clock.now().astimezone(timezone.utc)
        need = now + timedelta(seconds=self._scenario_max_injection_sec(scenario_id)) + CYCLE_COOLDOWN_DURATION
        need += HELD_REVERT_AFTER_CAPTURE_END + HELD_GUARD_MARGIN
        for record in held:
            deadline = parse_utc(record.started_at or self._format(now), field="decoy started_at") + timedelta(
                seconds=record.guard_sec
            )
            if deadline < need:
                return (
                    f"decoy {record.id} on {record.node}: its guard ends {self._format(deadline)}, before the "
                    f"recording and its revert would ({self._format(need)})"
                )
        return None

    def _scenario_max_injection_sec(self, scenario_id: str) -> int:
        """The scenario's ``execution.controller.runtime.max_injection_duration``, where manifests.py hands it to
        parse_controller (the controller's default when the manifest
        leaves it out). A manifest that cannot be found counts as the longest the held guard was sized for."""
        if self.manifest_root is None:
            return UNKNOWN_MAX_INJECTION_SEC
        for path in sorted([*self.manifest_root.glob("*.yaml"), *self.manifest_root.glob("*.yml")]):
            try:
                document = json.loads(path.read_bytes())
            except (OSError, ValueError):
                continue
            if document.get("id") == scenario_id:
                controller = ((document.get("execution") or {}).get("controller") or {}).get("runtime") or {}
                return duration_seconds(
                    controller.get("max_injection_duration", DEFAULT_MAX_INJECTION_SEC), field="max_injection_duration"
                )
        return UNKNOWN_MAX_INJECTION_SEC

    def _store_decoys(self, state: LiveQueueState, records: list[DecoyRecord]) -> LiveQueueState:
        state = state.model_copy(
            update={"cycle_decoys": records, "updated_at": self._format(self.clock.now())}
        )
        self._write(state)
        return state

    def _decoy_alarm_filter(
        self, decoys: list[DecoyRecord], now: datetime, buffer_start: datetime | None
    ):
        loaded = self._decoy_policy()
        grace = loaded[0].alarm_excuse_grace_sec if loaded is not None else 0

        def apply(alerts):
            return partition_decoy_alarms(
                alerts, decoys, grace_sec=grace, now=now, buffer_start=buffer_start
            )

        return apply

    async def _unsettled_decoy(self, state: LiveQueueState) -> str | None:
        """A decoy undone at the buffer starts a rollback rollout that nothing
        waited for. If it is still rolling when the buffer ends, the clean
        window the gate vouches for is not clean: restart the cycle."""
        loaded = self._decoy_policy()
        if loaded is None:
            return None
        executor = self._decoy_executor_for(loaded[0])
        for record in state.cycle_decoys:
            if record.node is not None and record.unsettled:
                # A VM decoy whose revert failed: its change may still be on the VM (review rv-t4u2 N4).
                return f"decoy {record.id} on {record.node} may still hold its change: {record.detail}"
            if record.status not in {"rolled_back", "failed"} or record.deployment is None:
                continue
            if record.kind not in ROLLOUT_KINDS:
                continue
            try:
                done = await asyncio.to_thread(executor.rollout_done, record)
            except Exception as error:
                return f"decoy {record.id} rollout state unreadable at buffer end: {error}"
            if not done:
                return f"decoy {record.id} rollback still rolling at buffer end"
        return None

    def _write_cycle_decoys(self, run_id: str, state: LiveQueueState) -> None:
        """<run-id>/decoys.json, forwarded by capture as --decoys-json into
        meta.json. Written only when the feature is on, including when the
        cycle drew zero decoys (that is a recording without decoys, not a
        recording from a runner that could not make them)."""
        if state.cycle_decoy_seed is None:
            return
        document = decoy_document(
            scenario_id=state.current_scenario_id or "",
            seed=state.cycle_decoy_seed,
            policy_sha256=state.cycle_decoy_policy_sha256,
            cycle_start=state.cycle_started_at,
            records=state.cycle_decoys,
        )
        path = self.runner.artifact_store.root / run_id / "decoys.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, raw = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                json.dump(document, stream, indent=2, sort_keys=True)
                stream.write("\n")
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(raw, path)
        finally:
            with suppress(FileNotFoundError):
                os.unlink(raw)

    def _cycle_contract(self, selected_ids: tuple[str, ...] | None = None) -> tuple[list[str], str]:
        """Freeze the v3 cycle's scenario list and its digest.

        Sourced from the same approved registry the v2 queue freezes, so both
        modes cover the same catalogue and inherit its manifest validation.
        CYCLE_SCENARIOS narrows it to a subset for a targeted recapture; ids
        outside the approved list are refused rather than run, since a typo
        there would otherwise produce a capture nobody asked for.
        """
        approved, digest = self._queue_contract()
        chosen = self.cycle_scenario_ids if selected_ids is None else selected_ids
        if not chosen:
            return approved, digest
        selected = list(chosen)
        if len(selected) != len(set(selected)):
            raise RuntimeError("cycle queue scenario ids must be unique")
        unknown = [item for item in selected if item not in set(approved)]
        if unknown:
            raise RuntimeError(f"cycle scenarios are not in the approved list: {sorted(unknown)}")
        for scenario_id in selected:
            load_scenario_metadata(self.runner.scenario_metadata_path, scenario_id)
        # Bind the digest to both the approved catalogue and the chosen subset:
        # either changing means a different run.
        encoded = json.dumps(selected, separators=(",", ":")).encode()
        return selected, hashlib.sha256(digest.encode() + encoded).hexdigest()

    def _preflight_gate(
        self, state: LiveQueueState, scenario_id: str
    ) -> tuple[LiveQueueState | None, PreflightVerdict | None]:
        """Decide whether ``scenario_id`` may inject now (R6).

        Returns ``(None, verdict)`` to proceed with injection (drop ``verdict``
        after start), or ``(new_state, None)`` to short-circuit this tick because
        the queue is waiting for a recheck, has skipped the scenario, or paused.
        With no probe wired the gate is inert: ``(None, None)``.
        """
        if not self._preflight_applies(scenario_id):
            return None, None
        now = self.clock.now().astimezone(timezone.utc)
        if state.preflight_retry_not_before is not None and now < parse_utc(
            state.preflight_retry_not_before, field="preflight_retry_not_before"
        ):
            return state, None
        waited_sec = state.preflight_attempts * int(
            PREFLIGHT_RECHECK_INTERVAL.total_seconds()
        )
        try:
            verdict = self._evaluate_preflight(now, waited_sec, scenario_id=scenario_id)
        except Exception as error:
            return self._probe_error_wait(state, scenario_id, error, now), None
        if verdict.is_clean:
            return None, verdict
        # Clean-slate sweep (2026-07-21 policy): when lingering incident
        # objects are the ONLY hard failure, closing them IS the R6 remedy —
        # capture-end auto-close cannot reach incidents left by failed runs or
        # opened organically between scenarios, and without this sweep they
        # starve the gate into a 30-scenario skip cascade. Any other failing
        # signal (5xx, p95, dead loadgen, firing alarms) still blocks.
        if self._sweep_lingering_incidents(verdict):
            try:
                verdict = self._evaluate_preflight(now, waited_sec, scenario_id=scenario_id)
            except Exception as error:
                return self._probe_error_wait(state, scenario_id, error, now), None
            if verdict.is_clean:
                return None, verdict

        attempts = state.preflight_attempts + 1
        if attempts >= PREFLIGHT_MAX_ATTEMPTS:
            advanced = state.model_copy(
                update={
                    "next_index": state.next_index + 1,
                    "skipped_scenario_ids": [*state.skipped_scenario_ids, scenario_id],
                    "preflight_attempts": 0,
                    "preflight_retry_not_before": None,
                    "reason": (
                        f"preflight timeout: skipped {scenario_id} ({verdict.verdict}): "
                        f"{self._not_clean_detail(verdict)}"
                    ),
                    "updated_at": self._format(now),
                }
            )
            if advanced.next_index >= len(advanced.scenario_ids):
                return self._complete(advanced), None
            self._write(advanced)
            return advanced, None

        waiting = state.model_copy(
            update={
                "preflight_attempts": attempts,
                "preflight_retry_not_before": self._format(now + PREFLIGHT_RECHECK_INTERVAL),
                "reason": (
                    f"preflight not clean ({verdict.verdict}): "
                    f"{self._not_clean_detail(verdict)}; "
                    f"recheck {attempts}/{PREFLIGHT_MAX_ATTEMPTS}"
                ),
                "updated_at": self._format(now),
            }
        )
        self._write(waiting)
        return waiting, None

    def _probe_error_wait(
        self, state: LiveQueueState, scenario_id: str, error: Exception, now: datetime
    ) -> LiveQueueState:
        """A probe that raised is transport, not a verdict — so wait, don't stop.

        Sibling of the readiness-gate hole fixed the same day: a dirty verdict
        already gets 6 x 5m of rechecks, but an exception ended the whole batch on
        the first occurrence. 119 answers both gates, and it resets connections
        under load (2026-08-04: ConnectionResetError here, again minutes later),
        so the batch died on a blip that cleared by itself. Spend the same budget;
        a probe still broken after it is an environment failure worth pausing on.
        """
        attempts = state.preflight_attempts + 1
        detail = f"{type(error).__name__}: {error}"
        if attempts >= PREFLIGHT_MAX_ATTEMPTS:
            return self._pause(
                state, f"preflight probe failed for {scenario_id}: {detail}"
            )
        waiting = state.model_copy(
            update={
                "preflight_attempts": attempts,
                "preflight_retry_not_before": self._format(now + PREFLIGHT_RECHECK_INTERVAL),
                "reason": (
                    f"preflight probe failed for {scenario_id} ({detail}); "
                    f"recheck {attempts}/{PREFLIGHT_MAX_ATTEMPTS}"
                ),
                "updated_at": self._format(now),
            }
        )
        self._write(waiting)
        return waiting

    def _evaluate_preflight(
        self,
        now: datetime,
        waited_sec: int,
        *,
        decoys: list[DecoyRecord] | None = None,
        buffer_start: datetime | None = None,
        scenario_id: str | None = None,
        tunnel_recheck: TunnelPingRecheck | None = None,
    ) -> PreflightVerdict:
        """R6 gate. With decoys in the cycle, a firing alarm that one of them
        explains (its target, inside its time span, decoy finished healthy) is
        not residue: it leaves ``active_alarms`` and is listed in the verdict's
        ``excused_alarms`` instead. Every other alarm still fails the gate.
        The scenario's domain picks the probe and the signal set (_preflight_probe_for)."""
        probe, domain = self._preflight_probe_for(scenario_id)
        if probe is None:
            raise RuntimeError(
                f"no preflight probe for domain {domain} (its operations are off: CIVIL_PETITION_OPS)"
            )
        set_filter = getattr(probe, "set_alarm_filter", None)
        decoy_filter = (
            None if decoys is None else self._decoy_alarm_filter(decoys, now, buffer_start)
        )
        held = held_excuses(decoys or [])
        set_held = getattr(probe, "set_held_decoys", None)
        if callable(set_filter):
            set_filter(decoy_filter)
        if callable(set_held):
            set_held(held)
        try:
            if tunnel_recheck is not None and tunnel_recheck.stage == "recollect":
                # The collect right after a passing tunnel recheck: no new tunnel read (TunnelPingRecheck).
                observations = probe.collect(now=now, reuse_tunnel_recheck=True)  # type: ignore[call-arg]
            else:
                observations = probe.collect(now=now)
        finally:
            if callable(set_filter):
                set_filter(None)
            if callable(set_held):
                set_held({})
        excused = None
        if decoy_filter is not None and callable(set_filter):
            excused = list(getattr(probe, "last_excused_alarms", None) or [])
        if tunnel_recheck is not None:
            observations = tunnel_recheck.apply(probe, observations, domain)
        checks = build_preflight_checks(observations, domain=domain)
        window = (self._format(now - PREFLIGHT_WINDOW_LEAD), self._format(now))
        verdict = evaluate_preflight(
            window=window,
            checks=checks,
            now=now,
            waited_sec=waited_sec,
            ai_judge=self.preflight_ai_judge,
            excused_alarms=excused,
            held_decoys=_held_decoy_meta(decoys or []) or None,
        )
        if tunnel_recheck is not None and tunnel_recheck.record is not None:
            verdict = verdict.model_copy(update={"tunnel_ping_recheck": dict(tunnel_recheck.record)})
        return verdict

    def _sweep_lingering_incidents(self, verdict: PreflightVerdict) -> bool:
        """Close lingering incidents when they are the only hard failure.

        A refused close used to vanish here: the gate then restarted the cycle
        with nothing but "(dirty)", and on 11-13 the first v4 recording lost a
        two-hour window to 102 incidents nobody could see it trying to close.
        The failure is now logged and kept on ``last_sweep_error`` for the
        restart or wait reason."""
        self.last_sweep_error = None
        failed = [check for check in verdict.checks if check.status == "fail"]
        if not failed or any(check.name != "open_incidents" for check in failed):
            return False
        try:
            from app.incident_close import close_open_incidents

            close_open_incidents()
            return True
        except Exception as error:
            detail = f"{type(error).__name__}: {error}"
            self.last_sweep_error = detail
            logger.warning("lingering incident sweep failed: %s", detail)
            return False

    def _not_clean_detail(self, verdict: PreflightVerdict) -> str:
        """Which checks kept the gate shut, with their values, plus a refused
        incident sweep. Goes into the queue reason (state file and log)."""
        parts = [
            f"{check.name}={check.value:g} ({check.status}, {check.op} {check.threshold:g})"
            for check in verdict.checks
            if check.status != "pass"
        ]
        if verdict.ai_judgement is not None and not verdict.ai_judgement.clean:
            parts.append(f"ai_judge: {verdict.ai_judgement.rationale[:200]}")
        sweep_error = getattr(self, "last_sweep_error", None)
        if sweep_error:
            parts.append(f"incident sweep failed: {sweep_error[:300]}")
        return "; ".join(parts) or "no failing check recorded"

    def _run_restore(
        self, args: list[str], *, timeout: int = 900
    ) -> "subprocess.CompletedProcess[str] | None":
        target = os.environ.get("MODEL_SNAPSHOT_SSH_TARGET")
        if not target:
            raise RuntimeError("MODEL_SNAPSHOT_SSH_TARGET is required for golden reset")
        ssh_key = self.required_paths["ssh_key"]
        creds = []
        for name in ("PG_PASSWORD", "PG_USER", "CH_PASSWORD", "LUCIDA_LOGIN_USER", "LUCIDA_LOGIN_PASSWORD"):
            value = os.environ.get(name)
            if value:
                creds.append(f"{name}={shlex.quote(value)}")
        remote = " ".join([*creds, "bash", shlex.quote(str(self.restore_script)), *(shlex.quote(a) for a in args)])
        try:
            return self._restore_runner(
                ["ssh", "-i", str(ssh_key), "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes",
                 "-o", "ConnectTimeout=10", target, remote],
                check=True, capture_output=True, text=True, timeout=timeout,
            )
        except subprocess.CalledProcessError as error:
            # capture_output swallows the script's diagnostics; without this the
            # pause reason only says "exit status 1" and the failure cannot be
            # diagnosed after the fact (observed 2026-07-21, twice).
            tail = "\n".join(str(error.stderr or error.stdout or "").splitlines()[-8:])
            raise RuntimeError(
                f"restore script exit {error.returncode}: {tail.strip() or 'no output captured'}"
            ) from error

    def _restore_golden(self, scenario_id: str) -> dict[str, Any] | None:
        """Freeze trainer + reset AI DB state + restart observer to a clean golden.

        In v2 this runs just before injection; in v3 it runs at cycle start.
        Returns the restored golden's identity (id/sha256, None when the result
        does not carry them) and its stream generation fields under "stream".
        None (no-op) unless golden reset is enabled."""
        if not self.golden_reset_enabled:
            return None
        args = ["--golden-root", str(self.golden_store_root), "--for-time", "now"]
        try:
            result = self._run_restore(args)
        except Exception:
            # Transient failures right at capture-end transitions (observer
            # connections still draining) have twice resolved on immediate
            # retry; give it one settle-and-retry before pausing the queue.
            time.sleep(self.restore_retry_delay_sec)
            result = self._run_restore(args)
        identity = self._parse_golden_result(result)
        stream = self._parse_golden_stream(result)
        observer = self._parse_golden_observer(result)
        return {**(identity or {"id": None, "sha256": None}), "stream": stream, "observer": observer}

    def _thaw_trainer(self) -> None:
        """Un-freeze the trainer. Fail-open: never block the queue on thaw."""
        if not self.golden_reset_enabled:
            return
        with suppress(Exception):
            self._run_restore(["--thaw"], timeout=60)

    def _write_preflight(self, run_id: str, verdict: PreflightVerdict) -> None:
        """Drop the verdict where ProductionCaptureInvoker forwards it to capture."""
        document = verdict.to_meta()
        if self.monitoring_load_probe is not None and self._monitoring_reading:
            # The 119 load reading this injection started on (MONITORING_LOAD_*); capture carries preflight.json
            # into meta.json as it is.
            document["monitoring_load_gate"] = {
                **self._monitoring_reading,
                "cpu_max_pct": self.monitoring_cpu_max_pct, "load1_max_limit": self.monitoring_load1_max,
                "steal_max_pct": self.monitoring_steal_max_pct,
            }
        self._write_preflight_document(run_id, document)

    def _record_monitoring_window(self, state: LiveQueueState, t2: datetime) -> None:
        """At cooldown entry, before the capture reads preflight.json (t2 + 20 minutes), add 119's highest CPU busy
        share and load from the cycle start to the injection end (``monitoring_load_window``), so the recording's
        meta says how loaded 119 was while it recorded (Q44 answer, task 1). A failed read is recorded as such."""
        if self.monitoring_load_peak is None or state.current_run_id is None or state.cycle_started_at is None:
            return
        path = self.runner.artifact_store.root / state.current_run_id / "preflight.json"
        if not path.is_file():
            return
        try:
            document = json.loads(path.read_text(encoding="utf-8"))
            try:
                peak = dict(self.monitoring_load_peak(parse_utc(state.cycle_started_at, field="cycle_started_at"), t2))
            except Exception as error:
                peak = {"error": f"{type(error).__name__}: {error}"[:300]}
            document["monitoring_load_window"] = peak
            self._write_preflight_document(state.current_run_id, document)
        except Exception as error:
            logger.warning("119 load window not recorded for %s: %s", state.current_run_id, error)

    def _write_preflight_document(self, run_id: str, document: Mapping[str, Any]) -> None:
        path = self.runner.artifact_store.root / run_id / "preflight.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, raw = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                json.dump(document, stream, indent=2, sort_keys=True)
                stream.write("\n")
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(raw, path)
        finally:
            with suppress(FileNotFoundError):
                os.unlink(raw)

    @staticmethod
    def _protection_window_reason(now: datetime) -> str | None:
        """Defer injection starts around the daily 00:00-02:00 KST clean window.

        Starts are blocked from 23:20 KST (worst-case injection 30m + recovery
        would cross midnight and poison the day's shared normal prefix) until
        02:30 KST (the 02:20 host cron has landed the dump by then).

        Returns None unconditionally when the protection is switched off — see
        _protection_window_enabled.
        """
        if not protection_window_enabled():
            return None
        kst = now.astimezone(ZoneInfo("Asia/Seoul")).time()
        if kst >= PROTECTION_WINDOW_START_KST or kst < PROTECTION_WINDOW_END_KST:
            return (
                "daily normal-segment protection window (23:20-02:30 KST): "
                "injection start deferred"
            )
        return None

    def _write_normal_segment_marker(self, run_id: str) -> None:
        """Point capture at today's shared daily normal segment (contract v2).

        The daily 00:00-02:00 KST dump is produced out-of-band (host cron on
        109); this only records where today's segment lives so the capture
        invoker forwards it as --normal-segment and builds assembled/.
        Fail-open: no dump for today means no marker and no assembled/.
        """
        root = os.environ.get("NORMAL_SEGMENT_ROOT")
        if not root:
            return
        domain = os.environ.get("NORMAL_SEGMENT_DOMAIN", "commerce")
        date_kst = self.clock.now().astimezone(ZoneInfo("Asia/Seoul")).strftime("%Y-%m-%d")
        segment = Path(root) / domain / date_kst
        if not (segment / "meta.json").is_file():
            return
        path = self.runner.artifact_store.root / run_id / "normal-segment.path"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"{segment}\n", encoding="utf-8")

    def _write_batch_marker(self, run_id: str, state: LiveQueueState) -> None:
        """Record which batch this run belongs to, inside the run's own artifacts.

        Without this the batch is only reconstructible from the queue state, which
        holds one batch at a time — once the next batch starts, the previous run's
        membership is gone. Comparing batches then means guessing from timestamps,
        and on 2026-08-09 three different guesses were all wrong: "the last N runs"
        pulled in runs from outside the batch, a one-hour gap detector missed the
        ~13 minute inter-batch pause, and fixed-size windows skewed because a batch
        retries some scenarios (F20-R ran three times inside one batch).

        Fail-open: a marker that cannot be written must never stop a run.
        """
        if state.queue_id is None:
            return
        try:
            path = self.runner.artifact_store.root / run_id / "batch.json"
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "queue_id": state.queue_id,
                        "index": state.next_index,
                        "started_at": state.started_at,
                    },
                    ensure_ascii=False,
                )
                + "\n",
                encoding="utf-8",
            )
        except OSError:
            return

    def _controller_evidence_error(self, run_id: str) -> str | None:
        state_path = self.runner.artifact_store.root / run_id / "state.json"
        result_path = self.runner.artifact_store.root / run_id / "result.json"
        if not state_path.is_file() or not result_path.is_file():
            return f"controller evidence missing: {run_id}"
        try:
            session = ControllerSession.model_validate_json(state_path.read_text(encoding="utf-8"))
        except Exception as error:
            return f"controller evidence invalid: {run_id}: {type(error).__name__}"
        if session.status != SessionStatus.CLEAN:
            return f"controller did not recover cleanly: {run_id}: {session.status.value}"
        if session.controller_state is None or session.controller_state.phase != ControllerPhase.SUCCEEDED:
            phase = session.controller_state.phase.value if session.controller_state else "missing"
            return f"controller success evidence failed: {run_id}: {phase}"
        return None

    def _controller_retry_reason(self, run_id: str) -> str | None:
        state_path = self.runner.artifact_store.root / run_id / "state.json"
        if not state_path.is_file():
            return None
        try:
            session = ControllerSession.model_validate_json(
                state_path.read_text(encoding="utf-8")
            )
        except Exception:
            return None
        if session.controller_state is None:
            return None
        return session.controller_state.reason

    def _retry_clean_window(self, scenario_id: str, run_id: str) -> timedelta:
        """Shortened wait only when every excuse condition is provably true (fail-closed)."""
        try:
            registry = json.loads(Path(self.scenario_registry_path).read_text(encoding="utf-8"))
            if registry["controllers"][scenario_id].get("mode") != "calibration":
                return inter_scenario_gap()
            result = json.loads(
                (self.runner.artifact_store.root / run_id / "result.json").read_text(encoding="utf-8")
            )
            if result.get("dirty") is not False:
                return inter_scenario_gap()
            if result.get("cleanup", {}).get("status") != "succeeded":
                return inter_scenario_gap()
            changes = result.get("level_changes") or []
            starts = [c.get("applied_at") for c in changes if c.get("applied_at")]
            ends = [c.get("effect_ended_at") for c in changes if c.get("effect_ended_at")]
            if not starts or len(ends) != len(starts):
                return inter_scenario_gap()
            span = parse_utc(max(ends), field="effect_ended_at") - parse_utc(
                min(starts), field="applied_at"
            )
            if span > RETRY_SHORT_INJECTION:
                return inter_scenario_gap()
        except Exception:
            return inter_scenario_gap()
        marker = self.runner.artifact_store.root / run_id / "clean-window-excused.json"
        marker.write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "scenario_id": scenario_id,
                    "reason": "calibration-retry-short-injection",
                    "injection_span_sec": int(span.total_seconds()),
                    "excused_at": self._format(self.clock.now()),
                },
                sort_keys=True,
            )
            + "\n",
            encoding="utf-8",
        )
        return RETRY_CLEAN_WINDOW_CALIBRATION

    def _capture_job(self, run_id: str) -> CaptureJob | None:
        return self.runner.capture_scheduler.snapshot().jobs.get(run_id)

    def _previous_t2(self, run_id: str | None) -> datetime | None:
        if run_id is None:
            return None
        job = self._capture_job(run_id)
        if job is not None:
            return parse_utc(job.t2, field="t2")
        path = self.runner.artifact_store.root / run_id / "state.json"
        if not path.is_file():
            return None
        try:
            session = ControllerSession.model_validate_json(path.read_text(encoding="utf-8"))
        except Exception:
            return None
        return session.t2

    def _queue_contract(self) -> tuple[list[str], str]:
        """Freeze the current approved list; later registry edits cannot alter this queue."""
        if self.scenario_registry_path is None and self.manifest_root is None:
            encoded = json.dumps(list(LIVE_SCENARIO_ORDER), separators=(",", ":")).encode()
            return list(LIVE_SCENARIO_ORDER), hashlib.sha256(encoded).hexdigest()
        if self.scenario_registry_path is None or self.manifest_root is None:
            raise RuntimeError("live registry and manifest root must be configured together")
        registry_bytes = self.scenario_registry_path.read_bytes()
        registry = json.loads(registry_bytes)
        scenario_ids = registry.get("live_scenario_ids")
        if not isinstance(scenario_ids, list) or not all(
            isinstance(item, str) and item for item in scenario_ids
        ):
            raise RuntimeError("live controller registry has no ordered scenario list")
        if scenario_ids[: len(LIVE_SCENARIO_ORDER)] != list(LIVE_SCENARIO_ORDER):
            raise RuntimeError("live controller registry changed the approved eight-scenario prefix")
        if len(scenario_ids) != len(set(scenario_ids)):
            raise RuntimeError("live controller registry contains duplicate scenario ids")
        manifests: dict[str, bytes] = {}
        for path in sorted([*self.manifest_root.glob("*.yaml"), *self.manifest_root.glob("*.yml")]):
            content = path.read_bytes()
            document = json.loads(content)
            manifest_id = document.get("id")
            if isinstance(manifest_id, str):
                manifests[manifest_id] = content
        digest = hashlib.sha256()
        digest.update(registry_bytes)
        for scenario_id in scenario_ids:
            load_scenario_metadata(self.runner.scenario_metadata_path, scenario_id)
            content = manifests.get(scenario_id)
            if content is None:
                raise RuntimeError(f"live manifest is missing: {scenario_id}")
            document = json.loads(content)
            controller = document.get("execution", {}).get("controller", {})
            if controller.get("live_enabled") is not True:
                raise RuntimeError(f"live manifest is not enabled: {scenario_id}")
            digest.update(scenario_id.encode())
            digest.update(content)
        return list(scenario_ids), digest.hexdigest()

    def ensure_worker(self) -> None:
        state = self.snapshot()
        if state.phase in ACTIVE_PHASES and (self._task is None or self._task.done()):
            self._task = asyncio.create_task(self._loop())

    async def _loop(self) -> None:
        while self.snapshot().phase in ACTIVE_PHASES:
            try:
                await self.tick()
            except Exception as error:
                async with self._lock:
                    await asyncio.to_thread(
                        self._pause,
                        self.snapshot(),
                        f"queue worker failed: {type(error).__name__}: {error}",
                    )
            await asyncio.sleep(self.poll_interval_sec)

    async def stop_worker(self) -> None:
        if self._task is None:
            return
        self._task.cancel()
        with suppress(asyncio.CancelledError):
            await self._task
        self._task = None

    def _pause(self, state: LiveQueueState, reason: str) -> LiveQueueState:
        logger.warning("live queue %s paused: %s", state.queue_id, reason)
        self._stop_cycle_topology()
        self._thaw_trainer()
        state = state.model_copy(
            update={
                "phase": "paused",
                "paused_from_phase": state.phase if state.phase != "paused" else state.paused_from_phase,
                "reason": reason,
                "updated_at": self._format(self.clock.now()),
            }
        )
        self._write(state)
        return state

    def _complete(self, state: LiveQueueState) -> LiveQueueState:
        self._stop_cycle_topology()
        self._thaw_trainer()
        state = state.model_copy(
            update={
                "phase": "completed",
                "current_scenario_id": None,
                "current_run_id": None,
                "clean_window_not_before": None,
                "pending_retry_capture_run_id": None,
                "reason": None,
                "updated_at": self._format(self.clock.now()),
            }
        )
        self._write(state)
        return state

    @staticmethod
    def _format(value: datetime) -> str:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("queue clock must be timezone-aware")
        return value.astimezone(timezone.utc).replace(microsecond=0).strftime("%Y-%m-%dT%H:%M:%SZ")

    def _write(self, state: LiveQueueState) -> None:
        self.state_path.parent.mkdir(parents=True, exist_ok=True, mode=0o750)
        fd, raw = tempfile.mkstemp(prefix=f".{self.state_path.name}.", dir=self.state_path.parent)
        temporary = Path(raw)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                stream.write(state.model_dump_json(indent=2))
                stream.write("\n")
                stream.flush()
                os.fsync(stream.fileno())
            os.chmod(temporary, 0o640)
            os.replace(temporary, self.state_path)
        finally:
            temporary.unlink(missing_ok=True)


_queue: LiveScenarioQueue | None = None


def vm_testbed_queue_settings() -> dict[str, Any]:
    """The queue's VM testbed gates from the environment (review rv-st4r L3: one place, under test). T's drift gate
    unless CIVIL_PETITION_OPS is off; S's drift gate under its own key unless CIVIL_PETITION_SMS_OPS is off; S's
    archive folder from PETITION_SMS_ARCHIVE_STATE_DIR; the pair record whenever either testbed is on."""
    t_ops, sms = get_vm_ops(), get_sms_ops()
    archive = os.environ.get("PETITION_SMS_ARCHIVE_STATE_DIR", "").strip()
    return {
        "vm_domain_state": t_ops.drift_detail if t_ops is not None else None,
        "vm_domain_states": {sms.domain.key: sms.drift_detail} if sms is not None else {},
        "sms_archive_state_dir": Path(archive) if archive else None,
        "vm_pair_state": current_pair_verdict if (t_ops is not None or sms is not None) else None,
    }


def monitoring_load_settings() -> dict[str, Any]:
    """The 119 load gate from the environment: on unless PREFLIGHT_119_LOAD_GATE is 0/off; limits
    PREFLIGHT_119_CPU_MAX_PCT, PREFLIGHT_119_LOAD1_MAX and PREFLIGHT_119_STEAL_MAX_PCT (defaults MONITORING_*)."""
    if os.environ.get("PREFLIGHT_119_LOAD_GATE", "1").strip().lower() in {"0", "false", "no", "off"}:
        return {"monitoring_load_probe": None, "monitoring_load_peak": None}
    from app.preflight_probe import monitoring_load, monitoring_load_peak

    return {
        "monitoring_load_probe": monitoring_load,
        "monitoring_load_peak": lambda start, end: monitoring_load_peak(start, end),
        "monitoring_cpu_max_pct": float(os.environ.get("PREFLIGHT_119_CPU_MAX_PCT", "") or MONITORING_CPU_MAX_PCT),
        "monitoring_load1_max": float(os.environ.get("PREFLIGHT_119_LOAD1_MAX", "") or MONITORING_LOAD1_MAX),
        "monitoring_steal_max_pct": float(
            os.environ.get("PREFLIGHT_119_STEAL_MAX_PCT", "") or MONITORING_STEAL_MAX_PCT
        ),
    }


def get_live_queue() -> LiveScenarioQueue:
    global _queue
    if _queue is None:
        runner = get_runner()
        state_path = Path(os.environ.get("LIVE_QUEUE_STATE_PATH", "/app/state/live-queue.json"))
        registry_path = Path(
            os.environ.get(
                "LIVE_CONTROLLER_REGISTRY_PATH",
                "/opt/lucida/scenario-contracts/registry/controllers.json",
            )
        )
        manifest_root = Path(
            os.environ.get("SCENARIO_MANIFEST_ROOT", "/app/scenario-manifests")
        )
        preflight_probe = None
        if os.environ.get("PREFLIGHT_PROBE", "on").lower() not in {"off", "0", "disabled"}:
            from app.preflight_probe import ProductionPreflightProbe

            preflight_probe = ProductionPreflightProbe()
        cycle_mode = os.environ.get("CYCLE_MODE", "").lower() in {"1", "true", "yes", "on"}
        topology_collector_factory = None
        if cycle_mode and os.environ.get("TOPOLOGY_SNAPSHOT", "on").lower() not in {
            "off", "0", "disabled"
        }:
            from app.topology_collector import (
                DEFAULT_INTERVAL_SEC,
                TopologyCollector,
                build_query_fetch,
            )

            interval = int(os.environ.get("TOPOLOGY_SNAPSHOT_INTERVAL_SEC", DEFAULT_INTERVAL_SEC))
            from app.incident_close import DEFAULT_QUERY_URL

            query_url = os.environ.get("LUCIDA_QUERY_URL") or DEFAULT_QUERY_URL

            def topology_collector_factory(bundle_dir: Path) -> TopologyCollector:
                return TopologyCollector(
                    bundle_dir=bundle_dir,
                    fetch=build_query_fetch(query_url=query_url),
                    clock=SystemClock(),
                    interval_sec=interval,
                    query_url=query_url,
                )

        # Decoy deployments (U7) are opt-in: DECOY_DEPLOYS=1 on a cycle-mode
        # runner. The policy is the testbed-services registry file shipped with
        # the scenario contracts.
        decoy_policy_path = None
        if cycle_mode and os.environ.get("DECOY_DEPLOYS", "").lower() in {"1", "true", "yes", "on"}:
            decoy_policy_path = Path(
                os.environ.get(
                    "DECOY_POLICY_PATH",
                    "/opt/lucida/scenario-contracts/registry/decoy-deployments.json",
                )
            )
        # CYCLE_SCENARIOS narrows a cycle run to a subset for targeted
        # single/subset recaptures (e.g. F01-G recalibration) without a code
        # change. Comma-separated ids; unset covers the whole approved registry.
        cycle_scenarios_env = os.environ.get("CYCLE_SCENARIOS", "").strip()
        cycle_scenario_ids = tuple(
            item.strip() for item in cycle_scenarios_env.split(",") if item.strip()
        )
        _queue = LiveScenarioQueue(
            runner,
            state_path,
            scenario_registry_path=registry_path,
            manifest_root=manifest_root,
            preflight_probe=preflight_probe,
            functional_readiness_enabled=True,
            golden_reset_enabled=golden_reset_enabled(
                os.environ.get("GOLDEN_RESET_ENABLED", "").lower()
                in {"1", "true", "yes", "on"}
            ),
            cycle_mode=cycle_mode,
            cycle_scenario_ids=cycle_scenario_ids,
            topology_collector_factory=topology_collector_factory,
            decoy_policy_path=decoy_policy_path,
            decoy_seed_base=os.environ.get("DECOY_SEED_BASE", "testbed-v4-decoy"),
            oracle_check_state_dir=(
                Path(os.environ["ORACLE_CHECK_STATE_DIR"])
                if os.environ.get("ORACLE_CHECK_STATE_DIR", "").strip()
                else None
            ),
            # Normally derived from last.json (check_period_hours); the variable is an override.
            oracle_check_max_age=(
                timedelta(seconds=int(os.environ["ORACLE_CHECK_MAX_AGE_SEC"]))
                if os.environ.get("ORACLE_CHECK_MAX_AGE_SEC", "").strip()
                else None
            ),
            # Civil-petition archive state: off until the periodic db01 read writes last.json (T4).
            archive_state_dir=(
                Path(os.environ["PETITION_ARCHIVE_STATE_DIR"])
                if os.environ.get("PETITION_ARCHIVE_STATE_DIR", "").strip()
                else None
            ),
            archive_state_max_facts_age=(
                timedelta(seconds=int(os.environ["PETITION_ARCHIVE_STATE_MAX_AGE_SEC"]))
                if os.environ.get("PETITION_ARCHIVE_STATE_MAX_AGE_SEC", "").strip()
                else ARCHIVE_STATE_DEFAULT_MAX_FACTS_AGE
            ),
            # On unless DOMAIN_PODS_CHECK=0 (a testbed without the rca-testbed- namespaces).
            domain_pods_probe=(
                None
                if os.environ.get("DOMAIN_PODS_CHECK", "1").strip().lower() in {"0", "false", "no", "off"}
                else testbed_pods_not_ready
            ),
            # VM testbed (civil-petition): its own preflight signals and the drift gate, both off unless
            # CIVIL_PETITION_OPS is on (app.vm_ops runs the management connections and the periodic read).
            domain_preflight_probes=vm_domain_probes() if preflight_probe is not None else {},
            **vm_testbed_queue_settings(),
            **monitoring_load_settings(),
        )
    return _queue
